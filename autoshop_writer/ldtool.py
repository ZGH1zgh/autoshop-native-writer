# -*- coding: utf-8 -*-
"""AutoShop .LD ladder program tool.

Verified capabilities (each was confirmed by opening the project in AutoShop V4.12
and compiling with F7):
  * network permutation  -- reorder whole network blocks, size-neutral, no ID changes
  * string rewriting     -- operands / constants / comments / CALL targets, any length
  * add / delete EMPTY networks -- requires the three synchronised fixes below

Not supported (AutoShop opens the project but the build produces nothing):
  * duplicating a network that contains elements
  * transplanting an element body into another network slot

CRITICAL: the u32 at offset 217 is a CUMULATIVE OBJECT COUNTER, not a network
count. Proven by comparing two AutoShop-produced backups of the same project:
the network count stayed 15 while this field went 17 -> 19. An empty network
happens to contribute exactly 1 object, which is why +-1 works for empty
networks but not for populated ones. Renumbering element ids, extending the
<id, link> table and bumping next_id were all tried and are NOT sufficient.

.LD layout
----------
  [0 .. 221)    plaintext header: 'AutoShop' magic, version strings,
                the constant 'clQobtqa', zeros, then a u32 at 217
  [221 .. )     network blocks
  tail          index tables: <u32 next_id><u32 count><count x u16 stride-3 array>
                followed by <u32 id><u32 link> pairs

Each network block = comment record + body:
  comment record:  0C 00 | u8 len | UTF-8 text
  body:            length-prefixed token strings, e.g.
                   04 "0.02"  02 "IN"  09 "TONR"  03 "K10"  0B "Timer_Q[37]"
An empty network body is exactly 64 bytes, so an empty network is 79 bytes.
"""
import os, sys, struct


HDR = 221


class LD:
    def __init__(self, data):
        self.raw = bytes(data)
        self.comments = self._find_comments()
        if not self.comments:
            raise ValueError('no network comment records found')

    # ---------- parsing ----------
    def _find_comments(self):
        d = self.raw
        res = []
        i = HDR
        while i < len(d) - 3:
            if d[i] == 0x0C and d[i + 1] == 0x00:
                ln = d[i + 2]
                if 1 <= ln <= 200 and i + 3 + ln <= len(d):
                    try:
                        s = d[i + 3:i + 3 + ln].decode('utf-8')
                    except Exception:
                        s = None
                    if s and all(32 <= ord(c) for c in s) and not any(c in '\r\n\t' for c in s):
                        res.append((i, ln, s))
                        i += 3 + ln
                        continue
            i += 1
        return res

    @property
    def network_count(self):
        return len(self.comments)

    def _blocks(self):
        """(start,end) for every network except the last (whose end is ambiguous)."""
        out = []
        for k in range(len(self.comments) - 1):
            out.append((self.comments[k][0], self.comments[k + 1][0]))
        return out

    def info(self):
        d = self.raw
        lines = []
        lines.append('file          : %d bytes' % len(d))
        lines.append('u32 @217      : %d (0x%X)' % (
            struct.unpack('<I', d[217:221])[0], struct.unpack('<I', d[217:221])[0]))
        lines.append('networks      : %d' % self.network_count)
        for k, (off, ln, txt) in enumerate(self.comments):
            end = self.comments[k + 1][0] if k + 1 < len(self.comments) else None
            span = (end - off) if end else None
            body = (span - 3 - ln) if span else None
            lines.append('  [%2d] @%-6d %-8s span=%-6s body=%-6s %r' %
                         (k, off, ln, span if span else '?', body if body else '?', txt))
        return '\n'.join(lines)

    # ---------- operations ----------
    def permute(self, order):
        """Reorder network blocks. Only blocks that have a known end can move."""
        blocks = self._blocks()
        n = len(blocks)
        if sorted(order) != list(range(n)):
            raise ValueError('order must be a permutation of 0..%d (last block is fixed)' % (n - 1))
        head = self.raw[:blocks[0][0]]
        segments = [self.raw[s:e] for s, e in blocks]
        tail = self.raw[blocks[-1][1]:]
        return LD(head + b''.join(segments[i] for i in order) + tail)

    def replace_token(self, old, new):
        """Replace a length-prefixed token (operand / instruction / comment text)."""
        ob = old.encode('utf-8') if isinstance(old, str) else old
        nb = new.encode('utf-8') if isinstance(new, str) else new
        if len(nb) > 255:
            raise ValueError('replacement longer than 255 bytes')
        pat = bytes([len(ob)]) + ob
        rep = bytes([len(nb)]) + nb
        d = self.raw
        cnt = 0
        out = b''
        i = 0
        while True:
            j = d.find(pat, i)
            if j < 0:
                out += d[i:]
                break
            out += d[i:j] + rep
            i = j + len(pat)
            cnt += 1
        self.last_count = cnt
        return LD(out), cnt

    def replace_text(self, old, new):
        """Replace comment/UTF-8 text occurrences with automatic length fix."""
        return self.replace_token(old, new)

    def set_comment(self, index, text):
        off, ln, _ = self.comments[index]
        nb = text.encode('utf-8')
        if len(nb) > 255:
            raise ValueError('comment longer than 255 bytes')
        d = self.raw
        return LD(d[:off] + b'\x0c\x00' + bytes([len(nb)]) + nb + d[off + 3 + ln:])

    # ---------- structural editing (verified against AutoShop compile) ----------
    # Changing the number of networks requires THREE synchronised fixes:
    #   1. insert/remove the network block itself
    #   2. update the trailing index table: <u32 count> + count x u16 stride-3 array
    #   3. update the u32 at offset 217  (observed to track count + 2)
    def _find_index_table(self, d, n):
        for p in range(len(d) - 8, max(0, len(d) - 4096), -1):
            if struct.unpack('<I', d[p:p + 4])[0] != n:
                continue
            if struct.unpack('<H', d[p + 4:p + 6])[0] != 0:
                continue
            vals = [struct.unpack('<H', d[p + 4 + 2 * k:p + 6 + 2 * k])[0]
                    for k in range(n)]
            if all(vals[i + 1] - vals[i] == 3 for i in range(1, n - 1)):
                return p, vals
        raise ValueError('index table not found (expected count %d)' % n)

    def _rebuild_table(self, d, pad, old_n, base):
        """Replace <u32 n><u16 0><n x u16 stride-3> with a table of length old_n+pad."""
        new_n = old_n + pad
        tp, vals = self._find_index_table(d, old_n)
        if not vals or len(vals) < 2:
            raise ValueError('degenerate index table')
        b = base if base is not None else vals[1]
        arr = [0] + [b + 3 * k for k in range(new_n - 1)]
        table = struct.pack('<I', new_n) + b'\x00\x00' + \
            b''.join(struct.pack('<H', v) for v in arr[1:])
        d = d[:tp] + table + d[tp + 4 + 2 * old_n:]
        old = struct.unpack('<I', d[217:221])[0]
        d = d[:217] + struct.pack('<I', old + pad) + d[221:]
        return d

    def _table_base(self):
        return self._find_index_table(self.raw, self.network_count)[1][1]

    def insert_network(self, at, source):
        """Clone network `source` and insert it before network `at`."""
        blocks = self._blocks()
        n = self.network_count
        base = self._table_base()
        if not (0 <= at <= len(blocks)) or not (0 <= source < len(blocks)):
            raise ValueError('index out of range')
        head = self.raw[:blocks[0][0]]
        segs = [self.raw[s:e] for s, e in blocks]
        tail = self.raw[blocks[-1][1]:]
        segs.insert(at, segs[source])
        d = head + b''.join(segs) + tail
        return LD(self._rebuild_table(d, +1, n, base))

    def delete_network(self, idx):
        """Remove network `idx`."""
        blocks = self._blocks()
        n = self.network_count
        base = self._table_base()
        if not (0 <= idx < len(blocks)):
            raise ValueError('index out of range (last network is not removable)')
        head = self.raw[:blocks[0][0]]
        segs = [self.raw[s:e] for s, e in blocks]
        del segs[idx]
        tail = self.raw[blocks[-1][1]:]
        d = head + b''.join(segs) + tail
        return LD(self._rebuild_table(d, -1, n, base))

    def build(self):
        return self.raw


def main():
    if len(sys.argv) < 2:
        print('usage: ldtool.py info|permute|replace|setcomment <file> [args]')
        return
    cmd, path = sys.argv[1], sys.argv[2]
    ld = LD(open(path, 'rb').read())
    if cmd == 'info':
        print(ld.info())
    elif cmd == 'permute':
        order = [int(x) for x in sys.argv[3:]]
        new = ld.permute(order)
        open(path, 'wb').write(new.build())
        print('permuted %d networks, file %d bytes' % (len(order), len(new.raw)))
    elif cmd == 'replace':
        new, cnt = ld.replace_token(sys.argv[3], sys.argv[4])
        open(path, 'wb').write(new.build())
        print('replaced %d occurrence(s) %r -> %r' % (cnt, sys.argv[3], sys.argv[4]))
    elif cmd == 'setcomment':
        new = ld.set_comment(int(sys.argv[3]), sys.argv[4])
        open(path, 'wb').write(new.build())
        print('comment %s set' % sys.argv[3])
    else:
        print('unknown command')


if __name__ == '__main__':
    main()
