"""独立核对八个内置工具名称，避免测试用被检验的生产目录生成预期结果。"""

SANDBOX_NAMES: frozenset[str] = frozenset({
    'read_file', 'write_file', 'powershell', 'read_job_output',
    'list_jobs', 'wait_job', 'cancel_job', 'write_stdin',
})
