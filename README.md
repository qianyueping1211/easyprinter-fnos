# Print for fnOS

Private packaging repository for a local fnOS deployment of EasyPrinter. The package keeps the existing easyprinter application ID and its persistent data paths. The Docker image comes from the EasyPrinter maintainer.

A version tag matching package/manifest builds a developer-signed FPK and publishes it with its SHA-256 checksum. A tag with a -repack.N suffix republishes the same manifest version. Signing inputs are stored as GitHub Actions secrets. No NAS data or signing material belongs in this repository.

## Word conversion

The app uses the local ONLYOFFICE Docs 10 conversion API for DOC and DOCX. Existing PDFs still use the standard PDF preview and print path. Other formats retain their existing conversion behavior.

The app starts easyprinter-fnos-onlyoffice in the existing easyprinter Compose project at 127.0.0.1:16380 when no healthy instance answers there. To use an existing local Docs instance, set its port and JWT secret in /var/apps/easyprinter/shares/easyprinter/data/onlyoffice.env before starting the app. The two setting names are ONLYOFFICE_PORT and ONLYOFFICE_JWT_SECRET. Restarting the app only stops its own managed converter.

The managed container loads files from /var/apps/easyprinter/shares/easyprinter/fonts. Keep locally licensed fonts in that directory. Restart the managed container after changing fonts.
