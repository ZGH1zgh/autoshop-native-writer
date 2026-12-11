from pathlib import Path
import struct,json,math
def u16(n):return struct.pack('<H',n)
def u32(n):return struct.pack('<I',n&0xffffffff)
def string(s):
 b=s.encode('utf-8');return (bytes([len(b)]) if len(b)<255 else b'\xff'+u16(len(b)))+b
class Reader:
 def __init__(self,b,p=0):self.b=b;self.p=p
 def take(self,n):v=self.b[self.p:self.p+n];self.p+=n;return v
 def h(self):return struct.unpack('<H',self.take(2))[0]
 def i(self):return struct.unpack('<I',self.take(4))[0]
 def s(self):
  n=self.take(1)[0]
  if n==255:n=self.h()
  return self.take(n).decode('utf-8')
def read_ld(b,p=217):
 r=Reader(b,p);count=r.h();nodes=[]
 for k in range(count):
  start=r.p;head=r.take(44);typ=r.h();text=r.s();tail=r.take(20);extra=None
  kind=struct.unpack_from('<I',head,4)[0]
  if kind==14:
   extra={'size':struct.unpack_from('<I',tail,16)[0],'version':r.s(),'en':r.s(),'ins':r.h(),'outs':r.h()}
   extra['strings']=[r.s() for _ in range(r.h())]
  elif kind==15:
   extra={'size':struct.unpack_from('<I',tail,16)[0],'version':r.s(),'en':r.s(),'instance':r.s(),'ins':r.h(),'outs':r.h()}
   extra['strings']=[r.s() for _ in range(r.h())]
  elif kind==16:
   extra={'size':struct.unpack_from('<I',tail,16)[0],'version':r.s(),'en':r.s(),'ins':r.h(),'outs':r.h()}
   extra['strings']=[r.s() for _ in range(r.h())]
  nodes.append(dict(id=struct.unpack_from('<I',head)[0],head=head.hex(),type=typ,text=text,tail=tail.hex(),extra=extra,start=start,end=r.p))
 return nodes,r.p
def encode_node(n):
 b=bytes.fromhex(n['head'])+u16(n['type'])+string(n['text'])+bytes.fromhex(n['tail'])
 if n['extra']:
  e=n['extra'];inst=string(e['instance']) if 'instance' in e else b''
  b+=string(e['version'])+string(e['en'])+inst+u16(e['ins'])+u16(e['outs'])+u16(len(e['strings']))+b''.join(string(s) for s in e['strings'])
 return b
def fb_vars(b):
 r=Reader(b,217);name=r.s();flags=r.take(4);count=r.i();vs=[]
 for _ in range(count):
  v=dict(type=r.s(),code=r.i(),name=r.s(),comment=r.s(),initial=r.s())
  v['category']=r.i();v['dims']=r.i();v['address']=r.i();v['retain']=r.i();vs.append(v)
 return name,flags,vs,r.p
def encode_var(v):
 return string(v['type'])+u32(v['code'])+string(v['name'])+string(v['comment'])+string(v['initial'])+b''.join(u32(v[k]) for k in ['category','dims','address','retain'])
def build_ld(header,networks,*,native_layout=False):
 nativeWidths=json.loads(Path('work/nativeWidths.json').read_text()) if Path('work/nativeWidths.json').exists() else {}
 nodes=[];points={0:{'out':[],'in':[]}};rows=[];row=0;step=0
 def node(kind,col,y,width,height,text,ni,left,extra=None,right=None):
  nonlocal step
  ident=y*100+col
  if right is None:
   right=step+1;step+=1
  points.setdefault(left,{'out':[],'in':[]})['out'].append(ident)
  points.setdefault(right,{'out':[],'in':[]})['in'].append(ident)
  h=struct.pack('<IIHIIHI4II',ident,kind,0,col,y,ni,ident,0,0,0,left,right)
  n=dict(id=ident,head=h.hex(),type=width,text=text,tail=(u32(kind)+u32(height)+u32(-1)+u32(0)+u32(14 if extra else 9999)).hex(),extra=extra)
  nodes.append(n);return right
 for ni,net in enumerate(networks):
  rows.append(row)
  ident=row*100
  n=dict(id=ident,head=struct.pack('<IIHIIHI4II',ident,11,0,0,row,ni+1,ident,0,0,0,0,0).hex(),type=12,text=net['comment'],tail=(u32(11)+u32(1)+u32(-1)+u32(0)+u32(9999)).hex(),extra=None)
  nodes.append(n)
  y=row+1
  rungs=net.get('rungs',[{'conditions':net.get('parts',[])[:-1],'actions':net.get('parts',[])[-1:]}])
  def width(part):
   k=part.get('kind',0);words=part['text'].split()
   cells=lambda word:1 if len(word)<=13 else 2
   if native_layout:
    if k in (0,1,2,3,6):return cells(part['text'])
    if k==7:return 1
    if k in (5,10):return 1+sum(cells(word) for word in words[1:])
   if part['text'] in nativeWidths:return nativeWidths[part['text']]
   if k in (0,1,2,3,6):return cells(part['text'])
   if k==7:return 1
   if k in (5,10):return 1+sum(cells(word) for word in words[1:])
   return part.get('width',1)
  def branch_mark(index):
   h=bytearray.fromhex(nodes[index]['head'])
   struct.pack_into('<I',h,28,1)
   nodes[index]['head']=h.hex()
  def chain(parts,col,y,previous):
   for part in parts:
    k=part.get('kind',0);w=width(part);height=part.get('height',2)
    previous=node(k,col,y,w,height,part['text'],0,previous,part.get('extra'))
    col+=w
   return col,previous
  def leading(parts):
   return parts
  def mark_fanout(start_index,point,column):
   indexes=[i for i in range(start_index,len(nodes))
            if struct.unpack_from('<I',bytes.fromhex(nodes[i]['head']),36)[0]==point
            and struct.unpack_from('<I',bytes.fromhex(nodes[i]['head']),4)[0] not in (8,11)]
   if len(indexes)<2:
    return
   for index in indexes[:-1]:
    branch_mark(index)
   occupied={n['id'] for n in nodes}
   locations=[nodes[i]['id']//100 for i in indexes]
   for yy in range(min(locations),max(locations),2):
    ident=yy*100+column
    if ident not in occupied:
     h=struct.pack('<IIHIIHI4II',ident,8,0,column,yy,0,ident,0,0,0,0,0)
     nodes.append(dict(id=ident,head=h.hex(),type=1,text='',tail=(u32(8)+u32(2)+u32(-1)+u32(0)+u32(9999)).hex(),extra=None))

  _VALID_KEYS={'comment','sections','group','prefix','alternatives','before_bypass','bypass','suffix','result','rungs','parts','blank_row'}
  def render(net,y,col=0,point=0):
   nonlocal step
   bad_keys=set(net.keys())-_VALID_KEYS
   if bad_keys:
    raise ValueError(f"Unknown ladder network key(s): {sorted(bad_keys)} (valid keys: {sorted(_VALID_KEYS)})")
   if 'group' in net and 'alternatives' not in net:
    start_col,start_point=chain(net['prefix'],col,y,point)
    start_index=len(nodes)
    for section in net['group']:
     y=render(section,y,start_col,start_point)
    mark_fanout(start_index,start_point,start_col)
    return y
   if 'alternatives' in net:
    branches=net['alternatives']
    lengths=[sum(width(part) for part in branch) for branch in branches]
    prefix=net.get('prefix',[])
    start_col,start_point=chain(prefix,col,y,point)
    maxcol=start_col+max(lengths)
    step+=1
    join=step
    first_row=y
    tails=[[ *branch, *[dict(kind=7,text='') for _ in range(maxcol-start_col-length)]]
             for branch,length in zip(branches,lengths)]
    def paths(tails,xx,yy,left):
     start_index=len(nodes)
     i=0
     while i<len(tails):
      first=tails[i][0]
      j=i+1
      if first['kind']!=7 and len(tails[i])>1:
       while j<len(tails) and len(tails[j])>1 and tails[j][0]==first:
        j+=1
      w=width(first)
      right=node(first['kind'],xx,yy,w,2,first['text'],0,left,
                 right=join if len(tails[i])==1 else None)
      if len(tails[i])==1:
       yy+=2
      else:
       yy=paths([tail[1:] for tail in tails[i:j]],xx+w,yy,right)
      i=j
     if left:
      mark_fanout(start_index,left,xx)
     return yy
    y=paths(tails,start_col,y,start_point)
    def vertical(column,top,bottom):
     occupied={n['id'] for n in nodes}
     for branch_y in range(top+2,bottom-2,2):
      ident=branch_y*100+column
      if ident in occupied:
       continue
      h=struct.pack('<IIHIIHI4II',ident,8,0,column,branch_y,0,ident,0,0,0,0,0)
      nodes.append(dict(id=ident,head=h.hex(),type=1,text='',tail=(u32(8)+u32(2)+u32(-1)+u32(0)+u32(9999)).hex(),extra=None))
    if 'rungs' in net or 'group' in net:
     input_y=y
     cur_y=first_row
     start_index=len(nodes)
     if 'group' in net:
      for section in net['group']:
       cur_y=render(section,cur_y,maxcol,join)
     else:
      cur_y=render({'rungs':net['rungs']},cur_y,maxcol,join)
     mark_fanout(start_index,join,maxcol)
     if input_y>first_row+2:
      if len([i for i in range(start_index,len(nodes)) if struct.unpack_from('<I',bytes.fromhex(nodes[i]['head']),36)[0]==join and struct.unpack_from('<I',bytes.fromhex(nodes[i]['head']),4)[0] not in (8,11)])==1:
       branch_mark(start_index)
      vertical(maxcol,first_row,input_y)
     return max(input_y,cur_y)
    results=net['result'] if isinstance(net['result'],list) else [net['result']]
    output_rows=set()
    bypass=net.get('bypass')
    if bypass:
     join_col=maxcol
     first=len(nodes)
     maxcol,join=chain(net['before_bypass'],maxcol,first_row,join)
     branch_mark(first)
     vertical(join_col,first_row,y)
     bypass_parts=bypass+[dict(kind=7,text='') for _ in range(maxcol-start_col-sum(map(width,bypass)))]
     y=paths([bypass_parts],start_col,y,start_point)
    suffix=net.get('suffix',[])
    if suffix:
     join_col=maxcol
     first=len(nodes)
     maxcol,join=chain(suffix,maxcol,first_row,join)
     branch_mark(first)
     vertical(join_col,first_row,y)
    input_y=y
    result_positions=[]
    cur_y=first_row
    for op in results:
     result_positions.append((cur_y,op))
     cur_y+=op.get('height',2)
    last_result_y=result_positions[-1][0] if result_positions else first_row
    max_wire_y=max(first_row if suffix else input_y-2,last_result_y)
    for output_y,op in result_positions:
     h=op.get('height',2)
     node(op['kind'],maxcol,output_y,width(op),h,op['text'],0,join,op.get('extra'))
     output_rows.add(output_y)
     if output_y<max_wire_y:
      branch_mark(len(nodes)-1)
    y=max(input_y,cur_y)
    for branch_y in range(first_row+2,max_wire_y,2):
     if branch_y in output_rows:
      continue
     ident=branch_y*100+maxcol
     h=struct.pack('<IIHIIHI4II',ident,8,0,maxcol,branch_y,0,ident,0,0,0,0,0)
     nodes.append(dict(id=ident,head=h.hex(),type=1,text='',tail=(u32(8)+u32(2)+u32(-1)+u32(0)+u32(9999)).hex(),extra=None))
    return y
   prefix=net.get('prefix',[])
   rungs=net['rungs']
   start_col,start_point=chain(leading(prefix),col,y,point)
   branch_start=len(nodes)
   for rung in rungs:
    parts=rung['conditions'] if prefix else leading(rung['conditions'])
    col,previous=chain(parts,start_col,y,start_point)
    conditionHeight=max([part.get('height',2) for part in parts]+[2])
    actionY=y
    for actionIndex,part in enumerate(rung['actions']):
     k=part.get('kind',0);w=width(part);height=part.get('height',2)
     node(k,col,actionY,w,height,part['text'],0,previous,part.get('extra'))
     if actionIndex<len(rung['actions'])-1:
      branch_mark(len(nodes)-1)
      for branch_y in range(actionY+2,actionY+height,2):
       ident=branch_y*100+col
       h=struct.pack('<IIHIIHI4II',ident,8,0,col,branch_y,0,ident,0,0,0,0,0)
       nodes.append(dict(id=ident,head=h.hex(),type=1,text='',tail=(u32(8)+u32(2)+u32(-1)+u32(0)+u32(9999)).hex(),extra=None))
     actionY+=height
    y=max(y+conditionHeight,actionY)
   if prefix:
    starts=[i for i in range(branch_start,len(nodes))
            if struct.unpack_from('<I',bytes.fromhex(nodes[i]['head']),36)[0]==start_point]
    for i in starts[:-1]:
     branch_mark(i)
    if len(starts)>1:
     start_rows={nodes[i]['id']//100 for i in starts}
     occupied={n['id'] for n in nodes}
     for branch_y in range(min(start_rows),max(start_rows),2):
      ident=branch_y*100+start_col
      if ident in occupied:
       continue
      h=struct.pack('<IIHIIHI4II',ident,8,0,start_col,branch_y,0,ident,0,0,0,0,0)
      nodes.append(dict(id=ident,head=h.hex(),type=1,text='',tail=(u32(8)+u32(2)+u32(-1)+u32(0)+u32(9999)).hex(),extra=None))
   return y
  for section in net.get('sections',[net]):
   y=render(section,y)
  row=max(y,row+3) if net.get('blank_row') else y
 graph=u32(len(points))
 for i,e in points.items():
  graph+=u32(i)+u32(len(e['out']))+b''.join(u32(j) for j in e['out'])+u32(len(e['in']))+b''.join(u32(j) for j in e['in'])+u16(0)
 footer=u16(0)+u32(max(255,row+1))+u32(len(points))+u32(len(rows))+b''.join(u16(i) for i in rows)+u32(0)+u32(len(nodes))+b''.join(u32(n['id'])+u32(-1) for n in nodes)+b'\xff\xfe\xff\0'
 nodes.sort(key=lambda n:n['id'])
 return header+u16(len(nodes))+b''.join(encode_node(n) for n in nodes)+graph+footer
