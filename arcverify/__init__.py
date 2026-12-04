"""arcverify — независимая проверка цифровых подписей Windows (Authenticode).

Пакет не зависит от сервера ARC и может использоваться Windows-клиентом.
"""

from arcverify.authenticode import SignatureInfo, inspect_file

__all__ = ["SignatureInfo", "inspect_file"]
__version__ = "0.2.0"
