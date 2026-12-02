'''统一校验插件显示名称和简短用途，供各类注册表及目录清单入口复用。'''

PLUGIN_DESCRIPTION_MAX_LENGTH = 80


def validate_plugin_metadata(plugin_id: str, name: object, description: object) -> None:
    '''拒绝缺失、空白或超长元数据，不替插件生成或截断文案。

    示例：validate_plugin_metadata('example.reader', '资料读取', '读取授权文件。')。
    描述最多 80 个 Unicode 字符，空格与标点也计入长度。
    '''
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f'INVALID_PLUGIN_NAME: {plugin_id}: name 必须是非空字符串')
    if not isinstance(description, str) or not description.strip():
        raise ValueError(
            f'INVALID_PLUGIN_DESCRIPTION: {plugin_id}: description 必须是非空字符串'
        )
    if len(description) > PLUGIN_DESCRIPTION_MAX_LENGTH:
        raise ValueError(
            f'INVALID_PLUGIN_DESCRIPTION: {plugin_id}: '
            f'description 不得超过 {PLUGIN_DESCRIPTION_MAX_LENGTH} 个字符'
        )
