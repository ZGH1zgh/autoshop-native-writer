# -*- coding: utf-8 -*-
"""AutoShop .hcpp container tool (reverse engineered).

Format
------
file = header(36) + zlib_stream(compressed_size) + tail(4)

header (little endian):
  0  ..4   b'PPCH'
  4  ..6   uint16 version   (0x0200 legacy, 0x0300 current)
  6  ..10  uint32 payload_size      (uncompressed)
 10  ..14  uint32 compressed_size
 14  ..30  16 bytes  zero / 0xCD filler (preserved verbatim)
 30  ..32  2 bytes   filler (preserved verbatim)
 32  ..36  uint32 member_count

payload = member records, then 4 filler bytes

record:
  uint32 record_size  (= 8 + name_len + 4 + data_len)
  uint32 name_len
  bytes  name            (version 0x0200: GBK / version 0x0300: UTF-8)
  uint32 data_len
  bytes  data

compression: zlib level 6

Name bytes are kept RAW so a load/save cycle never re-encodes them.
"""
import struct, zlib, os, sys, io, hashlib


HDR_LEN = 36


def decode_name(raw, version):
    for enc in (('utf-8',) if version >= 0x0300 else ()) + ('gb18030', 'utf-8', 'latin-1'):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.hex()


class Member:
    __slots__ = ('raw_name', 'data', 'version')

    def __init__(self, raw_name, data, version=0x0300):
        self.raw_name = raw_name
        self.data = data
        self.version = version

    @property
    def name(self):
        return decode_name(self.raw_name, self.version)

    def __repr__(self):
        return '<Member %s %d>' % (self.name, len(self.data))


class Container:
    def __init__(self):
        self.version = 0x0300
        self.members = []
        self.tail = b'\x00' * 4
        self.payload_filler = b'\x00' * 4
        self.hdr_14_30 = b'\x00' * 16
        self.hdr_30_32 = b'\x00' * 2

    @classmethod
    def load(cls, path):
        raw = open(path, 'rb').read()
        if raw[:4] != b'PPCH':
            raise ValueError('not a PPCH container: %r' % raw[:4])
        c = cls()
        c.version = struct.unpack('<H', raw[4:6])[0]
        usize = struct.unpack('<I', raw[6:10])[0]
        csize = struct.unpack('<I', raw[10:14])[0]
        c.hdr_14_30 = raw[14:30]
        c.hdr_30_32 = raw[30:32]
        count = struct.unpack('<I', raw[32:36])[0]
        payload = zlib.decompressobj().decompress(raw[HDR_LEN:HDR_LEN + csize])
        if len(payload) != usize:
            raise ValueError('payload size %d != declared %d' % (len(payload), usize))
        c.tail = raw[HDR_LEN + csize:HDR_LEN + csize + 4]

        off, i = 0, 0
        while i < count:
            recsize, namelen = struct.unpack('<II', payload[off:off + 8])
            raw_name = payload[off + 8:off + 8 + namelen]
            p = off + 8 + namelen
            dlen = struct.unpack('<I', payload[p:p + 4])[0]
            data = payload[p + 4:p + 4 + dlen]
            if len(data) != dlen:
                raise ValueError('truncated member #%d' % i)
            if recsize != 8 + namelen + 4 + dlen:
                raise ValueError('record %d size mismatch: %d != %d' % (i, recsize, 8 + namelen + 4 + dlen))
            c.members.append(Member(raw_name, data, c.version))
            off = p + 4 + dlen
            i += 1
        c.payload_filler = payload[off:]
        return c

    def build_payload(self):
        out = io.BytesIO()
        for m in self.members:
            recsize = 8 + len(m.raw_name) + 4 + len(m.data)
            out.write(struct.pack('<II', recsize, len(m.raw_name)))
            out.write(m.raw_name)
            out.write(struct.pack('<I', len(m.data)))
            out.write(m.data)
        out.write(self.payload_filler if self.payload_filler else b'\x00' * 4)
        return out.getvalue()

    def build(self, tail=None):
        payload = self.build_payload()
        comp = zlib.compress(payload, 6)
        hdr = bytearray(b'PPCH')
        hdr += struct.pack('<H', self.version)
        hdr += struct.pack('<I', len(payload))
        hdr += struct.pack('<I', len(comp))
        hdr += self.hdr_14_30
        hdr += self.hdr_30_32
        hdr += struct.pack('<I', len(self.members))
        assert len(hdr) == HDR_LEN
        return bytes(hdr) + comp + (tail if tail is not None else self.tail)

    def save(self, path, tail=None):
        open(path, 'wb').write(self.build(tail=tail))

    def get(self, name):
        for m in self.members:
            if m.name == name:
                return m
        return None

    def names(self):
        return [m.name for m in self.members]


def cmd_info(path):
    c = Container.load(path)
    print('file   : %s (%d bytes)' % (path, os.path.getsize(path)))
    print('version: 0x%04X   members: %d   tail: %s' % (c.version, len(c.members), c.tail.hex(' ')))
    print()
    print('%-40s %10s' % ('name', 'size'))
    for m in c.members:
        print('%-40s %10d' % (m.name, len(m.data)))


def cmd_roundtrip(path):
    c = Container.load(path)
    rebuilt = c.build()
    orig = open(path, 'rb').read()
    if rebuilt == orig:
        print('OK byte-identical  %-50s %7d bytes  %3d members' %
              (os.path.basename(path), len(orig), len(c.members)))
        return True
    print('DIFFERS %s orig=%d rebuilt=%d' % (path, len(orig), len(rebuilt)))
    for i in range(min(len(orig), len(rebuilt))):
        if orig[i] != rebuilt[i]:
            print('  first diff at %d: %s vs %s' % (i, orig[i:i+12].hex(' '), rebuilt[i:i+12].hex(' ')))
            break
    return False


def cmd_unpack(path, outdir):
    c = Container.load(path)
    os.makedirs(outdir, exist_ok=True)
    for m in c.members:
        safe = m.name.replace('/', '_').replace('\\', '_')
        open(os.path.join(outdir, safe), 'wb').write(m.data)
    print('extracted %d members -> %s' % (len(c.members), outdir))


if __name__ == '__main__':
    cmd = sys.argv[1]
    if cmd == 'info':
        cmd_info(sys.argv[2])
    elif cmd == 'roundtrip':
        for p in sys.argv[2:]:
            cmd_roundtrip(p)
    elif cmd == 'unpack':
        cmd_unpack(sys.argv[2], sys.argv[3])
    else:
        print('usage: hcpptool.py info|roundtrip|unpack <file...> [outdir]')
