import warnings

from lokarpg.cli import main

warnings.warn("`rpgmv_id` is deprecated; use `lokarpg` instead", DeprecationWarning, stacklevel=2)
if __name__ == "__main__":
    raise SystemExit(main())
