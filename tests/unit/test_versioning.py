import pytest

from scaf_cli.errors import ScafValidationError
from scaf_cli.version import __version__
from scaf_cli.versioning import require_minimum_version


@pytest.mark.parametrize(
    "required", ["1", "1.0", "v1.0.0", "1.0.0-", "1.0.0\n", " 1.0.0", "١.0.0"]
)
def test_rejects_non_semver_minimum(required):
    with pytest.raises(ScafValidationError, match="_min_scaf_version"):
        require_minimum_version(required, "1.26.2")


def test_uses_semver_prerelease_order():
    with pytest.raises(ScafValidationError, match="requires Scaf 2.0.0"):
        require_minimum_version("2.0.0", "2.0.0-rc.1")


def test_ignores_semver_build_metadata_for_precedence():
    require_minimum_version("1.26.2+template.9", "1.26.2+build.1")


def test_omitted_minimum_allows_running_version():
    require_minimum_version(None, __version__)
