"""Command-line entry point for the RoBeatsMeta optimizer service."""

if __name__ == "__main__":
    from .service.http import main

    raise SystemExit(main())
