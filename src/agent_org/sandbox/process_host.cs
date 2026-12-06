/* 在受管 PowerShell 进程内运行脚本，将真正的宿主输入请求发到独立控制管道。
   安装示例：在所选 PowerShell 版本中用 Add-Type -Path process_host.cs
   -OutputAssembly <受信目录>/AgentOrg.Host.dll 编译，然后由宿主绑定该程序集。 */
using System;
using System.Collections.Generic;
using System.Collections.ObjectModel;
using System.Globalization;
using System.IO;
using System.Management.Automation;
using System.Management.Automation.Host;
using System.Management.Automation.Runspaces;
using System.Security;
using System.Text;
using Microsoft.Win32.SafeHandles;

namespace AgentOrg
{
    /* 让系统通过正常的二进制模块加载策略验证 Host。保留调用端的实际语言模式。 */
    [Cmdlet("Invoke", "AgentOrgCommandHost")]
    public sealed class InvokeCommandHost : PSCmdlet
    {
        [Parameter(Mandatory = true)]
        public string Script
        {
            get;
            set;
        }

        [Parameter(Mandatory = true)]
        public long EventHandle
        {
            get;
            set;
        }

        [Parameter(Mandatory = true)]
        public long AnswerHandle
        {
            get;
            set;
        }

        [Parameter(Mandatory = true)]
        public int FrameBudget
        {
            get;
            set;
        }

        /* 示例由 WindowsProcess 的固定引导代码传入四个参数，唯一管道结果为退出码。 */
        protected override void ProcessRecord()
        {
            WriteObject(CommandHost.Run(
                Script, EventHandle, AnswerHandle, FrameBudget, SessionState.LanguageMode
            ));
        }
    }

    /* 为一次命令启动一个独立 Runspace。示例由 WindowsProcess 的固定启动代码调用 Run。 */
    public sealed class CommandHost : PSHost
    {
        private readonly Guid instance = Guid.NewGuid();
        private readonly CommandUI ui;
        private int? exitCode;

        private CommandHost(CommandUI userInterface)
        {
            ui = userInterface;
        }

        /* 可信启动器传入同一次创建时继承的控制管道。标准流继续提供给原生程序。 */
        public static int Run(
            string script,
            long eventHandle,
            long answerHandle,
            int frameBudget,
            PSLanguageMode languageMode)
        {
            using (var events = OpenPipe(eventHandle, FileAccess.Write))
            using (var answers = OpenPipe(answerHandle, FileAccess.Read))
            using (var writer = new StreamWriter(events, new UTF8Encoding(false)))
            using (var reader = new StreamReader(answers, Encoding.UTF8))
            {
                writer.AutoFlush = true;
                var host = new CommandHost(new CommandUI(writer, reader, frameBudget));
                var initial = InitialSessionState.CreateDefault();
                initial.LanguageMode = languageMode;
                using (var runspace = RunspaceFactory.CreateRunspace(host, initial))
                using (var shell = PowerShell.Create())
                {
                    runspace.Open();
                    runspace.SessionStateProxy.Path.SetLocation(Environment.CurrentDirectory);
                    shell.Runspace = runspace;
                    shell.Streams.Error.DataAdded += delegate(
                        object sender, DataAddedEventArgs entry)
                    {
                        Console.Error.WriteLine(shell.Streams.Error[entry.Index]);
                    };
                    // Out-Default 在输出到达时调用 UI，后台长命令可以随时续读。
                    shell.AddScript(script, false).AddCommand("Out-Default");
                    try
                    {
                        shell.Invoke();
                        return host.exitCode ?? (shell.HadErrors ? 1 : 0);
                    }
                    catch (RuntimeException error)
                    {
                        Console.Error.WriteLine(error.Message);
                        return host.exitCode ?? 1;
                    }
                }
            }
        }

        private static Stream OpenPipe(long handle, FileAccess access)
        {
            return new FileStream(new SafeFileHandle(new IntPtr(handle), true), access);
        }

        public override string Name
        {
            get
            {
                return "AgentOrg";
            }
        }

        public override Version Version
        {
            get
            {
                return typeof(CommandHost).Assembly.GetName().Version;
            }
        }

        public override Guid InstanceId
        {
            get
            {
                return instance;
            }
        }

        public override CultureInfo CurrentCulture
        {
            get
            {
                return CultureInfo.CurrentCulture;
            }
        }

        public override CultureInfo CurrentUICulture
        {
            get
            {
                return CultureInfo.CurrentUICulture;
            }
        }

        public override PSHostUserInterface UI
        {
            get
            {
                return ui;
            }
        }
        public override void SetShouldExit(int code)
        {
            exitCode = code;
        }
        public override void EnterNestedPrompt()
        {
            throw new NotSupportedException("此执行器没有嵌套终端。");
        }
        public override void ExitNestedPrompt()
        {
            throw new NotSupportedException("此执行器没有嵌套终端。");
        }
        public override void NotifyBeginApplication()
        {
        }
        public override void NotifyEndApplication()
        {
        }
    }

    /* 管道宿主的屏幕输出和交互实现。示例：Read-Host 进入 Prompt 或 ReadLine。 */
    internal sealed class CommandUI : PSHostUserInterface
    {
        private readonly StreamWriter events;
        private readonly StreamReader answers;
        private readonly int frameBudget;
        private readonly object sync = new object();

        internal CommandUI(StreamWriter eventWriter, StreamReader answerReader, int budget)
        {
            events = eventWriter;
            answers = answerReader;
            frameBudget = budget;
        }

        public override PSHostRawUserInterface RawUI
        {
            get
            {
                return null;
            }
        }

        private static string Field(string text)
        {
            return Convert.ToBase64String(Encoding.UTF8.GetBytes(text ?? ""));
        }

        private void Publish(string message)
        {
            // 所有帧仅含 ASCII；把潜在超长提示在生产端也限制住。
            if (message.Length + Environment.NewLine.Length > frameBudget)
            {
                throw new InvalidOperationException("交互提示超过宿主单帧预算。");
            }
            events.WriteLine(message);
        }

        /* 每次只保留一个明确交互；无效选择沿用请求编号，必须重新收取答复。 */
        private string Ask(string prompt, IList<string> choices, Predicate<string> accept)
        {
            lock (sync)
            {
                string id = Guid.NewGuid().ToString("N");
                var fields = new List<string> { "request", id, Field(prompt) };
                foreach (string choice in choices)
                {
                    fields.Add(Field(choice));
                }
                Publish(string.Join("\t", fields.ToArray()));
                while (true)
                {
                    string line = answers.ReadLine();
                    if (line == null)
                    {
                        throw new EndOfStreamException("宿主已关闭交互答复通道。");
                    }
                    string[] parts = line.Split('\t');
                    if (parts.Length != 2 || parts[0] != id)
                    {
                        continue;
                    }
                    string reply = Encoding.UTF8.GetString(Convert.FromBase64String(parts[1]));
                    reply = reply.TrimEnd('\r', '\n');
                    if (accept(reply))
                    {
                        Publish("accepted\t" + id);
                        return reply;
                    }
                    Publish("retry\t" + id);
                }
            }
        }

        public override string ReadLine()
        {
            return Ask("请输入文本", new string[0], AcceptText);
        }

        private static bool AcceptText(string answer)
        {
            return true;
        }

        public override int PromptForChoice(
            string caption, string message,
            Collection<ChoiceDescription> choices, int defaultChoice)
        {
            var labels = new List<string>();
            foreach (ChoiceDescription choice in choices)
            {
                labels.Add(choice.Label);
            }
            int index = -1;
            Ask(caption + "\n" + message, labels, delegate(string answer)
            {
                if (answer.Length == 0 && defaultChoice >= 0 && defaultChoice < labels.Count)
                {
                    index = defaultChoice;
                    return true;
                }
                if (int.TryParse(answer, out index) && index >= 0 && index < labels.Count)
                {
                    return true;
                }
                for (int i = 0; i < labels.Count; i++)
                {
                    string label = labels[i].Replace("&", "");
                    int marker = labels[i].IndexOf('&');
                    bool hotkey = marker >= 0 && marker + 1 < labels[i].Length
                        && string.Equals(labels[i].Substring(marker + 1, 1), answer,
                                         StringComparison.OrdinalIgnoreCase);
                    if (hotkey || string.Equals(label, answer, StringComparison.OrdinalIgnoreCase))
                    {
                        index = i;
                        return true;
                    }
                }
                return false;
            });
            return index;
        }

        public override Dictionary<string, PSObject> Prompt(
            string caption, string message, Collection<FieldDescription> descriptions)
        {
            var result = new Dictionary<string, PSObject>();
            foreach (FieldDescription field in descriptions)
            {
                if (field.ParameterTypeFullName == typeof(SecureString).FullName
                    || field.ParameterTypeFullName == typeof(PSCredential).FullName)
                {
                    throw CredentialError();
                }
                string prompt = string.Join(" ", new string[] {
                    caption, message, field.Name
                }).Trim();
                string reply = Ask(prompt, new string[0], AcceptText);
                result.Add(field.Name, PSObject.AsPSObject(reply));
            }
            return result;
        }

        /* 凭据和 SecureString 需要宿主的专用通道，禁止从模型工具接收。 */
        private static NotSupportedException CredentialError()
        {
            return new NotSupportedException("凭据输入需要可信用户界面。");
        }
        public override SecureString ReadLineAsSecureString()
        {
            throw CredentialError();
        }
        public override PSCredential PromptForCredential(
            string caption, string message, string userName, string targetName)
        {
            throw CredentialError();
        }
        public override PSCredential PromptForCredential(
            string caption, string message, string userName, string targetName,
            PSCredentialTypes types, PSCredentialUIOptions options)
        {
            throw CredentialError();
        }
        public override void Write(string value)
        {
            Console.Write(value);
        }
        public override void Write(ConsoleColor foreground, ConsoleColor background, string value)
        {
            Console.Write(value);
        }
        public override void WriteLine(string value)
        {
            Console.WriteLine(value);
        }
        public override void WriteErrorLine(string value)
        {
            Console.Error.WriteLine(value);
        }
        public override void WriteDebugLine(string value)
        {
            Console.Error.WriteLine(value);
        }
        public override void WriteVerboseLine(string value)
        {
            Console.Error.WriteLine(value);
        }
        public override void WriteWarningLine(string value)
        {
            Console.Error.WriteLine(value);
        }
        public override void WriteProgress(long sourceId, ProgressRecord record)
        {
            // 此宿主没有进度条屏幕。进度不是 stdout/stderr 的新增字节。
        }
    }
}
