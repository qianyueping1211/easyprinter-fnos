from dataclasses import dataclass, field
from typing import Any, Dict, Optional


@dataclass
class ConvertOptions:
    sheet: Optional[str] = None
    orientation: Optional[str] = None
    scale_mode: str = 'ORIGINAL'
    paper_size: Optional[str] = None


@dataclass
class ConvertResult:
    success: bool
    output_path: Optional[str] = None
    engine: str = ''
    duration_ms: int = 0
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    page_count: int = 0
    version: Optional[str] = None
    details: Dict[str, Any] = field(default_factory=dict)


class DocumentConverter:
    name = 'UNKNOWN'

    def is_available(self):
        raise NotImplementedError

    def status(self):
        return {'available': bool(self.is_available()), 'engine': self.name}

    def convert(self, input_file, output_file=None, options=None):
        raise NotImplementedError
