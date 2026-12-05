# Print for fnOS

Private packaging repository for a local fnOS deployment of EasyPrinter. The package keeps the existing easyprinter application ID and its persistent data paths. The Docker image comes from the EasyPrinter maintainer.

A version tag matching package/manifest builds a developer-signed FPK and publishes it with its SHA-256 checksum. Signing inputs are stored as GitHub Actions secrets. No NAS data or signing material belongs in this repository.
