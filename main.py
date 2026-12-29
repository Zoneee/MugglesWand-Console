"""Stable Windows and source entry point for MugglesWand Console."""


def main() -> None:
    from console.app.startup import main as start

    start()


if __name__ == "__main__":
    main()
else:
    import sys

    from console.ui.pages import capture as implementation

    implementation.main = main
    sys.modules[__name__] = implementation
