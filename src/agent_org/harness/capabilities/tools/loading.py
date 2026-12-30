'''提供内置能力目录的位置，不在导入时执行目录扫描。'''
from pathlib import Path


CAPABILITIES_ROOT: Path = Path(__file__).resolve().parents[1]
