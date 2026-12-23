"""장면 검색 테스트용 아주 작은 ONNX 모델. `onnx` 패키지 없이 protobuf 바이트를 직접 만든다.

실제 모델(visual.onnx)처럼 입력이 고정 배치 `float [1, 3, 224, 224]`이고, 채널별 평균을 `[1, 3]`으로 내보낸다.
"""


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        value, low = value >> 7, value & 0x7F
        out.append(low | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _field(number: int, payload) -> bytes:
    if isinstance(payload, int):
        return _varint(number << 3) + _varint(payload)
    payload = payload.encode() if isinstance(payload, str) else payload
    return _varint(number << 3 | 2) + _varint(len(payload)) + payload


def _value(name: str, shape) -> bytes:
    dims = b''.join(_field(1, _field(1, size)) for size in shape)
    tensor = _field(1, 1) + _field(2, dims)  # elem_type FLOAT, shape
    return _field(1, name) + _field(2, _field(1, tensor))


def _node(op: str, inputs, output: str, attributes: bytes = b'') -> bytes:
    return b''.join(_field(1, name) for name in inputs) + _field(2, output) + _field(4, op) + attributes


def image_model(*, batch: int = 1, rows: int = 1) -> bytes:
    """입력 `[batch, 3, 224, 224]` → 채널 평균 `[batch * rows, 3]`. rows가 2면 한 장에 두 줄을 내는 잘못된 모델이다."""
    nodes = [_node('GlobalAveragePool', ['image'], 'pooled'), _node('Flatten', ['pooled'], 'flat')]
    last = 'flat'
    if rows > 1:
        axis = _field(5, _field(1, 'axis') + _field(3, 0) + _field(20, 2))  # AttributeProto: name, i, type INT
        nodes.append(_node('Concat', ['flat'] * rows, 'stacked', axis))
        last = 'stacked'
    nodes.append(_node('Identity', [last], 'embedding'))
    graph = (b''.join(_field(1, node) for node in nodes) + _field(2, 'scene-test')
             + _field(11, _value('image', (batch, 3, 224, 224))) + _field(12, _value('embedding', (batch * rows, 3))))
    return _field(1, 8) + _field(8, _field(2, 13)) + _field(7, graph)  # ir_version, opset 13, graph
