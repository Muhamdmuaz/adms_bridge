import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1] / "adms_bridge"


def test_scan_page_version_matches_app_version():
	"""The scan page shows a 'reload' banner when its VS_VERSION differs from the app version, so both must be
	bumped together, or the banner never goes away."""
	app = re.search(r'__version__\s*=\s*"([^"]+)"', (ROOT / "__init__.py").read_text()).group(1)
	js = (ROOT / "adms_bridge" / "page" / "veneer_scan" / "veneer_scan.js").read_text()
	page = re.search(r'const VS_VERSION = "([^"]+)"', js).group(1)
	assert page == app
