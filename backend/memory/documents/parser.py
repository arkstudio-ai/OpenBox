"""Compatibility entry point for the shared document parser."""
from core.document_parser import (DocumentError, EXTENSIONS, HtmlText, MAX_BYTES, MAX_CHARS, VERSION,
                                  decode, docx_text, main, parse, split_text, table)


if __name__ == "__main__":
    main()
