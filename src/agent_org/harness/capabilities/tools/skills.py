'''兼容旧版 Skill 管理器导入，所有状态均由 skills.manager 维护。'''

from ..skills.manager import SkillManager

__all__ = ['SkillManager']
