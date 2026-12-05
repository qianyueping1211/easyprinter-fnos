"""Compatibility facade for the fnOS print pipeline.

Office documents are converted locally with LibreOffice. The cloud server only
stores/delivers the original upload; conversion deliberately stays on the NAS,
matching the Windows client architecture.
"""
from converters.manager import ConversionManager


doc_converter = ConversionManager()
