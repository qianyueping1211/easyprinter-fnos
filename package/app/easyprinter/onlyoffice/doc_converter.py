"""Use ONLYOFFICE for Word while preserving the original print pipeline."""
from pathlib import Path

from converters.manager import ConversionManager
from easyprinter_onlyoffice import OnlyOfficeConverter, WORD_EXTENSIONS


class PrintConversionManager(ConversionManager):
    def __init__(self):
        super().__init__()
        self.onlyoffice = OnlyOfficeConverter()

    def convert(self, input_file, output_file=None, options=None):
        if Path(input_file).suffix.lower() in WORD_EXTENSIONS:
            return self.onlyoffice.convert(input_file, output_file)
        return super().convert(input_file, output_file, options)

    def status(self):
        return {**super().status(), 'word_engine': self.onlyoffice.name,
                'onlyoffice': self.onlyoffice.status()}


doc_converter = PrintConversionManager()
