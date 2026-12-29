"""Allowlist shared by both portable builds. Never copy a user's sample directory."""
import shutil
from pathlib import Path

SAMPLE_DIR = Path('模拟账套')
GROUP_DIR = SAMPLE_DIR / '集团往来'
SAMPLE_FILES = (
    *(SAMPLE_DIR / f'模拟数据_{kind}.xlsx' for kind in ('序时账', '科目余额表', '资产负债表', '利润表')),
    GROUP_DIR / '使用说明.md',
    *(GROUP_DIR / f'{company}-{kind}.csv' for company in ('海岬商贸', '青屿物流') for kind in ('序时账', '逐户余额')),
)


def copy_examples(root: Path, destination: Path):
    for relative in SAMPLE_FILES:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / relative, target)
