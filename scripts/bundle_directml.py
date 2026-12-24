# GPL libmpv와 같은 프로세스로 실행되므로 Microsoft 독점 DirectML.dll은 번들에 싣지 않고
# Windows 내장 DirectML.dll을 사용한다(ADR-0011).
EXCLUDED_DIRECTML_DLL = 'directml.dll'
