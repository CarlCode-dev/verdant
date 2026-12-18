"""Pull the alert rules and Alertmanager config out of values.yaml so that
promtool / amtool can check them (used by CI and monitoring/tests)."""

import sys
from pathlib import Path

import yaml

here = Path(__file__).parent
values = yaml.safe_load((here / "values.yaml").read_text(encoding="utf-8"))
out = Path(sys.argv[1]) if len(sys.argv) > 1 else here / "build"
out.mkdir(parents=True, exist_ok=True)

(out / "verdant-rules.yaml").write_text(
    yaml.safe_dump(values["additionalPrometheusRulesMap"]["verdant"], sort_keys=False)
)
(out / "alertmanager.yaml").write_text(
    yaml.safe_dump(values["alertmanager"]["config"], sort_keys=False)
)
print(f"wrote {out}/verdant-rules.yaml and {out}/alertmanager.yaml")
