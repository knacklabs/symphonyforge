"""Compatibility path for forge.workflows.cloud."""
import sys

from .workflows import cloud

if __name__ == "__main__":
    raise SystemExit(cloud.main())
else:
    sys.modules[__name__] = cloud
