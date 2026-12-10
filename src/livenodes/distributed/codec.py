"""Value codec for the network transport: a small tagged binary format, no pickle by default.

Supported: None, bool, int (64 bit inline, bigger ones as decimal text), float, complex, str, bytes,
bytearray, list, tuple, dict, numpy arrays (dtype from an allow-list: no object or void dtypes) and numpy
scalars. Decoding checks every length against the remaining buffer and limits the nesting depth, so a
malformed payload raises DecodeError instead of allocating or recursing without bound.

Arrays are decoded as writable views into the payload buffer when it is a bytearray (no second copy).

Pickle: only when the caller passes ``allow_pickle=True`` to both encode and decode, for values the codec
can't express. The transport only does that on authenticated connections where both sides opted in (see
docs/advanced/distributed_hosts.md).
"""
import pickle
import struct

import numpy as np

MAX_DEPTH = 64

_NONE, _TRUE, _FALSE = b'N', b'T', b'F'
_INT, _BIGINT, _FLOAT, _COMPLEX = b'i', b'I', b'd', b'c'
_STR, _BYTES, _LIST, _TUPLE, _DICT = b's', b'b', b'l', b't', b'm'
_ARRAY, _SCALAR, _PICKLE = b'a', b'g', b'P'

_Q = struct.Struct('<q')
_D = struct.Struct('<d')
_DD = struct.Struct('<dd')
_U32 = struct.Struct('<I')
_U64 = struct.Struct('<Q')

# bool, signed/unsigned int, float, complex, datetime/timedelta, bytes/str (fixed width)
_ALLOWED_KINDS = frozenset('biufcmMSU')
_INT64_MIN, _INT64_MAX = -(1 << 63), (1 << 63) - 1


class EncodeError(TypeError):
    pass


class DecodeError(ValueError):
    pass


def _dtype_str(dtype):
    if dtype.kind not in _ALLOWED_KINDS or dtype.fields is not None or dtype.subdtype is not None \
            or dtype.itemsize == 0:
        raise EncodeError(f'numpy dtype {dtype} is not supported over the network')
    return dtype.str.encode('ascii')


def _check_dtype(raw):
    try:
        dtype = np.dtype(raw.decode('ascii'))
    except Exception as err:
        raise DecodeError(f'bad dtype {raw!r}') from err
    # itemsize 0 ('S0', 'U0'): numpy allocates such arrays as 'S1'/'U1', so a tiny payload could claim a
    # huge shape with 0 data bytes
    if dtype.kind not in _ALLOWED_KINDS or dtype.fields is not None or dtype.subdtype is not None \
            or dtype.itemsize == 0:
        raise DecodeError(f'dtype {dtype} not allowed')
    return dtype


def encode(value, allow_pickle=False):
    """Encode value to bytes. Raises EncodeError for values the codec can't express (unless pickle is allowed)."""
    out = bytearray()
    _encode(value, out.extend, allow_pickle, 0)
    return out


def _encode(value, w, allow_pickle, depth):
    if depth > MAX_DEPTH:
        raise EncodeError('value nested too deeply')
    t = type(value)
    if value is None:
        w(_NONE)
    elif t is bool:
        w(_TRUE if value else _FALSE)
    elif t is int:
        if _INT64_MIN <= value <= _INT64_MAX:
            w(_INT)
            w(_Q.pack(value))
        else:
            raw = str(value).encode('ascii')
            w(_BIGINT)
            w(_U32.pack(len(raw)))
            w(raw)
    elif t is float:
        w(_FLOAT)
        w(_D.pack(value))
    elif t is str:
        raw = value.encode('utf-8', 'surrogatepass')
        w(_STR)
        w(_U32.pack(len(raw)))
        w(raw)
    elif t is list or t is tuple:
        w(_LIST if t is list else _TUPLE)
        w(_U32.pack(len(value)))
        for item in value:
            _encode(item, w, allow_pickle, depth + 1)
    elif t is dict:
        w(_DICT)
        w(_U32.pack(len(value)))
        for key, item in value.items():
            _encode(key, w, allow_pickle, depth + 1)
            _encode(item, w, allow_pickle, depth + 1)
    elif t is np.ndarray:
        try:
            dtype = _dtype_str(value.dtype)
        except EncodeError:
            if allow_pickle:
                return _encode_pickle(value, w)
            raise
        w(_ARRAY)
        w(bytes((len(dtype),)))
        w(dtype)
        if value.ndim > 32:
            raise EncodeError('too many dimensions')
        w(bytes((value.ndim,)))
        for dim in value.shape:
            w(_U64.pack(dim))
        # raw C-order bytes, without a copy when the array is contiguous already
        data = np.ascontiguousarray(value).reshape(-1).view(np.uint8)
        w(_U64.pack(data.size))
        w(memoryview(data))
    elif t is bytes or t is bytearray or t is memoryview:
        raw = bytes(value)
        w(_BYTES)
        w(_U32.pack(len(raw)))
        w(raw)
    elif t is complex:
        w(_COMPLEX)
        w(_DD.pack(value.real, value.imag))
    elif isinstance(value, np.generic):
        try:
            dtype = _dtype_str(value.dtype)
        except EncodeError:
            if allow_pickle:
                return _encode_pickle(value, w)
            raise
        raw = value.tobytes()
        w(_SCALAR)
        w(bytes((len(dtype),)))
        w(dtype)
        w(_U32.pack(len(raw)))
        w(raw)
    elif allow_pickle:
        _encode_pickle(value, w)
    else:
        raise EncodeError(f'values of type {t.__module__}.{t.__qualname__} can not be sent over the network '
                          '(supported: None, bool, int, float, complex, str, bytes, list, tuple, dict, numpy arrays '
                          'and scalars; or enable allow_pickle on both ends)')


def _encode_pickle(value, w):
    try:
        raw = pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)
    except Exception as err:
        raise EncodeError(f'could not pickle {type(value)}: {err!r}') from err
    w(_PICKLE)
    w(_U64.pack(len(raw)))
    w(raw)


def decode(buf, allow_pickle=False):
    """Decode one value that spans the whole buffer (bytes, bytearray or memoryview)."""
    mv = memoryview(buf)
    if mv.ndim != 1 or mv.format not in ('B', 'b', 'c'):
        mv = mv.cast('B')
    try:
        value, pos = _decode(mv, 0, allow_pickle, 0)
    except DecodeError:
        raise
    except (struct.error, IndexError, UnicodeDecodeError, ValueError, TypeError, OverflowError,
            MemoryError, RecursionError) as err:
        raise DecodeError(f'malformed payload: {err!r}') from err
    if pos != len(mv):
        raise DecodeError(f'{len(mv) - pos} trailing bytes')
    return value


def _need(mv, pos, n):
    end = pos + n
    if n < 0 or end > len(mv):
        raise DecodeError('truncated payload')
    return end


def _decode(mv, pos, allow_pickle, depth):
    if depth > MAX_DEPTH:
        raise DecodeError('payload nested too deeply')
    end = _need(mv, pos, 1)
    tag = bytes(mv[pos:end])
    pos = end
    if tag == _NONE:
        return None, pos
    if tag == _TRUE:
        return True, pos
    if tag == _FALSE:
        return False, pos
    if tag == _INT:
        end = _need(mv, pos, 8)
        return _Q.unpack_from(mv, pos)[0], end
    if tag == _FLOAT:
        end = _need(mv, pos, 8)
        return _D.unpack_from(mv, pos)[0], end
    if tag == _COMPLEX:
        end = _need(mv, pos, 16)
        re, im = _DD.unpack_from(mv, pos)
        return complex(re, im), end
    if tag in (_STR, _BYTES, _BIGINT):
        end = _need(mv, pos, 4)
        (n,) = _U32.unpack_from(mv, pos)
        pos, end = end, _need(mv, end, n)
        raw = bytes(mv[pos:end])
        if tag == _STR:
            return raw.decode('utf-8', 'surrogatepass'), end
        if tag == _BYTES:
            return raw, end
        if n > 4096:
            raise DecodeError('integer too long')
        return int(raw.decode('ascii')), end
    if tag in (_LIST, _TUPLE, _DICT):
        end = _need(mv, pos, 4)
        (n,) = _U32.unpack_from(mv, pos)
        pos = end
        # every element takes at least one byte: reject counts the buffer can't hold before looping
        _need(mv, pos, n * (2 if tag == _DICT else 1))
        if tag == _DICT:
            res = {}
            for _ in range(n):
                key, pos = _decode(mv, pos, allow_pickle, depth + 1)
                val, pos = _decode(mv, pos, allow_pickle, depth + 1)
                try:
                    res[key] = val
                except TypeError as err:
                    raise DecodeError(f'unhashable dict key {type(key)}') from err
            return res, pos
        items = []
        for _ in range(n):
            item, pos = _decode(mv, pos, allow_pickle, depth + 1)
            items.append(item)
        return (items if tag == _LIST else tuple(items)), pos
    if tag == _ARRAY:
        end = _need(mv, pos, 1)
        n = mv[pos]
        pos, end = end, _need(mv, end, n)
        dtype = _check_dtype(bytes(mv[pos:end]))
        pos = end
        end = _need(mv, pos, 1)
        ndim = mv[pos]
        pos = end
        if ndim > 32:
            raise DecodeError('too many dimensions')
        end = _need(mv, pos, 8 * ndim)
        shape = struct.unpack_from(f'<{ndim}Q', mv, pos)
        pos = end
        end = _need(mv, pos, 8)
        (n,) = _U64.unpack_from(mv, pos)
        pos, end = end, _need(mv, end, n)
        count = 1
        for dim in shape:
            count *= dim
        if count * dtype.itemsize != n:
            raise DecodeError(f'array size mismatch: shape {shape} of {dtype} vs {n} bytes')
        if n == 0:
            return np.empty(shape, dtype=dtype), end
        arr = np.frombuffer(mv[pos:end], dtype=dtype).reshape(shape)
        return arr, end
    if tag == _SCALAR:
        end = _need(mv, pos, 1)
        n = mv[pos]
        pos, end = end, _need(mv, end, n)
        dtype = _check_dtype(bytes(mv[pos:end]))
        pos = end
        end = _need(mv, pos, 4)
        (n,) = _U32.unpack_from(mv, pos)
        pos, end = end, _need(mv, end, n)
        if n != dtype.itemsize:
            raise DecodeError('scalar size mismatch')
        return np.frombuffer(mv[pos:end], dtype=dtype)[0], end
    if tag == _PICKLE:
        if not allow_pickle:
            raise DecodeError('received a pickled value, but pickle is not enabled on this connection')
        end = _need(mv, pos, 8)
        (n,) = _U64.unpack_from(mv, pos)
        pos, end = end, _need(mv, end, n)
        try:
            return pickle.loads(mv[pos:end]), end
        except Exception as err:
            raise DecodeError(f'could not unpickle: {err!r}') from err
    raise DecodeError(f'unknown tag {tag!r}')
