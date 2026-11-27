from pathlib import Path
import shutil

expected = Path(r"outputs")
workspace = Path(r".")
target = expected.resolve(strict=True)
root = workspace.resolve(strict=True)

if target != expected or root not in target.parents:
    raise SystemExit(f"target verification failed: {target}")

stage = root / "work" / "output_seed"
stage.mkdir(parents=True, exist_ok=True)
seeds = ["collect_cards.py", "requirements.txt", "使用说明.txt"]
for name in seeds:
    shutil.copy2(target / name, stage / name)

for child in list(target.iterdir()):
    if child.is_dir() and not child.is_symlink():
        shutil.rmtree(child)
    else:
        child.unlink()

for name in seeds:
    shutil.copy2(stage / name, target / name)

print(f"cleaned={target}")
print("remaining=" + ",".join(sorted(p.name for p in target.iterdir())))
