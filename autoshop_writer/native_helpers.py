"""Existing, project-independent AutoShop file-format helpers."""

import re
import struct
import xml.etree.ElementTree as ET

try:
    from . import native_ld as ld
    from .native_ld import Reader
except ImportError:
    import native_ld as ld
    from native_ld import Reader

HCP_FORMAT_KEY = b"clSoftwareS"


def getnodes(f):
 b=f.read_bytes(); off=217 if f.suffix.lower()=='.ld' else b.find(b'AutoShop',8)+205
 # Node ID also appears in header at byte 20. Column and row determine same ID.
 nodes=[]
 for m in re.finditer(rb'(?=(.{4}[\x00-\x18]\x00\x00\x00))',b[off:], re.S):
  i=off+m.start()
  if i+67>len(b):continue
  ident,k,_,x,y,ni,ident2=struct.unpack_from('<IIHIIHI',b,i)
  if ident!=ident2 or x>1000 or y>50000 or ident!=100*y+x:continue
  j=i+46; size=b[j]; j+=1
  if size==255:size=struct.unpack_from('<H',b,j)[0];j+=2
  end=j+size
  if end+20>len(b) or struct.unpack_from('<I',b,end)[0]!=k or (k!=15 and struct.unpack_from('<I',b,end+8)[0]!=0xffffffff):continue
  try:t=b[j:end].decode('utf8')
  except UnicodeError:continue
  if '\x00' in t:continue
  nodes.append((y,x,k,t,ni))
 nodes.sort()
 return nodes


def nets(f):
 result=[];net=None
 for y,x,k,t,ni in getnodes(f):
  if k==11:net=[ni,t,[]];result.append(net)
  elif net:net[2].append(t)
 return result


def gv(f):
 b=f.read_bytes();r=ld.Reader(b,217);count=r.i();v=[]
 for _ in range(count):
  k=r.i();assert r.i()==k
  nm=r.s();ini=r.s();fl=r.take(8);note=r.s()
  assert r.take(3)==b'\xff\xfe\xff'
  al=r.take(1)[0];alias=r.take(al*2).decode('utf-16le');r.take(9 if k==128 else 8)
  kind=''
  if k==128:
   assert r.i()==128
   sub=r.i();num=r.i()
   if sub in (64,256):kind=r.s()
   r.take(12)
  elif k in (64,256):
   kind=r.s()
  v.append((nm,k,fl[0],alias,note,kind))
 assert r.p==len(b),(r.p,len(b))
 return v


def stdef(f):
 r=ld.Reader(f.read_bytes(),217);nm=r.s();k=r.i();v=[(r.s(),r.i(),r.s(),r.s()) for i in range(r.i())];assert r.p==len(r.b);return v


def blockvars(f):
 b=f.read_bytes()
 if f.suffix.lower()=='.fc':
  r=ld.Reader(b,217);name=r.s();r.take(4);v=[]
  for j in range(r.i()):
   t=r.s();k=r.i();n=r.s();c=r.s();ct=r.i();r.i();r.i();v.append((n,ct,c))
  return v
 return [(v['name'],v['category'],v['comment']) for v in ld.fb_vars(b)[2]]


def decode_metadata(raw):
    return bytes(((value ^ (offset & 0xfe if offset % 2 == 0 else 0))
                  - HCP_FORMAT_KEY[offset % len(HCP_FORMAT_KEY)]) & 0xff
                 for offset, value in enumerate(raw))


def encode_metadata(xml):
    return bytes(((value + HCP_FORMAT_KEY[offset % len(HCP_FORMAT_KEY)]) & 0xff)
                 ^ (offset & 0xfe if offset % 2 == 0 else 0)
                 for offset, value in enumerate(xml))


def serialize_metadata(root):
    ET.indent(root, space='\t')
    text = '<?xml version="1.0" encoding="UTF-16"?>\r\n'
    text += ET.tostring(root, encoding='unicode', short_empty_elements=False).replace('\n', '\r\n')
    return encode_metadata(text.encode('utf-16'))


def global_records(raw):
    reader = Reader(raw, 217)
    fields = {}
    for _ in range(reader.i()):
        record_start = reader.p
        kind = reader.i()
        assert reader.i() == kind
        name = reader.s()
        start = reader.p
        initial = reader.s()
        initial_field = (initial, start, reader.p)
        reader.take(8)
        start = reader.p
        comment = reader.s()
        comment_field = (comment, start, reader.p)
        assert reader.take(3) == b'\xff\xfe\xff'
        alias_len = reader.take(1)[0]
        reader.take(alias_len * 2)
        reader.take(9 if kind == 128 else 8)
        size = 0
        if kind == 128:
            assert reader.i() == 128
            element_kind = reader.i()
            size = reader.i()
            if element_kind in (64, 256):
                reader.s()
            reader.take(12)
        elif kind in (64, 256):
            reader.s()
        fields[name] = ((initial_field, comment_field, size), raw[record_start:reader.p])
    assert reader.p == len(raw)
    return fields


def global_fields(raw):
    return {name: fields for name, (fields, _) in global_records(raw).items()}


def call(kind, name, inputs, outputs, instance=None, inouts=()):
    operands = [value for _, value in (*inputs, *inouts, *outputs)]
    pins = [f'{pin}|1|{direction}'
            for direction, group in ((0, inputs), (2, inouts), (1, outputs)) for pin, _ in group]
    words = [f'CALL_{kind}', name, *([instance] if instance else []), *operands]
    # Native AutoShop FB/FC box width: blocks with no outputs and short names/inputs (e.g. axisControl)
    # render at width=4; overshooting to width=5 causes AutoShop paste to backfill a stray WIRE_H (kind=7).
    max_in_arg = max((len(v) for _, v in (*inputs, *inouts)), default=0)
    max_in_pin = max((len(p) for p, _ in (*inputs, *inouts)), default=0)
    box_w = 4 if (len(outputs) == 0 and len(name) <= 14 and max_in_arg <= 16 and max_in_pin <= 14) else 5
    return dict(kind=15 if instance else 16, text=' '.join(words), width=box_w,
                height=2 + 2 * max(len(inputs) + len(inouts), len(outputs)),
                extra=dict(pou=name, instance=instance, ins=len(inputs) + len(inouts), outs=len(outputs),
                           operands=operands, pins=pins))


def build_single_ladder(ld, header, body, system_axis='Axis_0', **layout):
    encode_node = ld.encode_node

    def encode_axis_call(node):
        extra = node['extra']
        if extra and 'pou' in extra:
            kind = 15 if extra['instance'] else 16
            tail = bytes.fromhex(node['tail'])[:16] + ld.u32(kind)
            base = encode_node(dict(node, tail=tail.hex(), extra=None))
            operands = [extra['pou'], *extra['operands'], *extra['pins']]
            instance = ld.string(extra['instance']) if extra['instance'] else b''
            return (base + ld.string('0.01') + ld.string('???') + instance
                    + ld.u16(extra['ins']) + ld.u16(extra['outs']) + ld.u16(len(operands))
                    + b''.join(map(ld.string, operands)))
        if not node['extra'] or 'instance' not in node['extra']:
            return encode_node(node)
        # Native CALL_FB uses a separate record layout with an INOUT pin mode of 2.
        tail = bytes.fromhex(node['tail'])[:16] + ld.u32(15)
        ordinary_record = encode_node(dict(node, tail=tail.hex(), extra=None))
        axis_operand = node['extra'].get('axis_operand', '-')
        axis_ref = node['extra'].get('axis_ref', system_axis)
        operands = ['axisControl', axis_ref, axis_operand, 'axisRef|1|0', 'axis|1|2']
        return (ordinary_record + ld.string('0.01') + ld.string('???') + ld.string(node['extra']['instance'])
                + ld.u16(2) + ld.u16(0) + ld.u16(len(operands)) + b''.join(map(ld.string, operands)))

    ld.encode_node = encode_axis_call
    try:
        return ld.build_ld(header, body, **layout)
    finally:
        ld.encode_node = encode_node


def build_ladders(ld, header, main, routines, system_axis, **layout):
    return {f'{name}.LD': build_single_ladder(ld, header, body, system_axis, **layout)
            for name, body in {'MAIN': main, **routines}.items()}
