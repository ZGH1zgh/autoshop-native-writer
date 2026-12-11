"""Write the standalone AutoShop project using the prior file-based toolchain."""

import argparse
from copy import deepcopy
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET


parser = argparse.ArgumentParser(description=__doc__)
for name in ('base', 'ladder-tools', 'container-tools', 'archive-template', 'io-reference', 'output'):
    parser.add_argument('--' + name, type=Path)
parser.add_argument('--project-name', default='easy521IoValidation')
parser.add_argument('--local-input-reference', type=Path, metavar='MODULE_CFG',
                    help='build the two-input-group sample using a GL20 configuration reference')
mode = parser.add_mutually_exclusive_group()
mode.add_argument('--refresh-comments', type=Path, metavar='PROJECT_DIR')
mode.add_argument('--check-comments', type=Path, metavar='PROJECT_DIR')
mode.add_argument('--partition-variables', type=Path, metavar='PROJECT_DIR')
args = parser.parse_args()
required = ['ladder_tools', 'container_tools']
if not (args.refresh_comments or args.check_comments or args.partition_variables):
    required += ['base', 'archive_template', 'io_reference', 'output']
missing = ['--' + name.replace('_', '-') for name in required if getattr(args, name) is None]
if missing:
    parser.error('missing arguments: ' + ', '.join(missing))
sys.path[:0] = [str(args.ladder_tools), str(args.container_tools)]
from native_ld import Reader, build_ld, encode_node, read_ld, string, u32
from hcpptool import Container, Member


HCP_FORMAT_KEY = b'clSoftwareS'
GLOBAL_COMMENTS = {
    'inputPointer': '输入指针',
    'outputPointer': '输出指针',
    'groupIndex': '组索引',
    'bitIndex': '组内位号 0～7',
    'inputGroupCount': '输入组数',
    'outputGroupCount': '输出组数',
    'startButton': '启动按钮',
    'runPermit': '运行允许',
    'testLampCommand': '测试灯命令',
    'inputBits': '输入采集',
    'outputCommands': '输出命令',
    'inputStatus': '输入状态',
    'outputStatus': '输出状态',
}
MEMBER_COMMENTS = {
    'inputGroupStatus.stru': '输入状态位',
    'outputGroupStatus.stru': '输出状态位',
}
INPUT_POINT_COMMENTS = ('启动按钮', '运行允许', *('未使用',) * 6)
OUTPUT_POINT_COMMENTS = ('测试灯', *('未使用',) * 7)
IO_ARRAY_NAMES = ('inputBits', 'outputCommands', 'inputStatus', 'outputStatus')
PACKED_ARRAY_NAMES = ('inputBits', 'outputCommands')
EXTENSION_POINT_COMMENTS = ('扩展首位', *('未使用',) * 7)
INDEX_COMMENTS = {
    'inputGroupIndex': '输入组索引',
    'inputBitIndex': '组内位号 0～7',
    'outputGroupIndex': '输出组索引',
    'outputBitIndex': '组内位号 0～7',
}
VARIABLE_TABLES = {
    '输入变量表.gvt': ('inputPointer', 'inputGroupIndex', 'inputBitIndex',
                  'inputGroupCount', 'inputBits', 'inputStatus'),
    '输出变量表.gvt': ('outputPointer', 'outputGroupIndex', 'outputBitIndex',
                  'outputGroupCount', 'outputCommands', 'outputStatus'),
    '工艺变量表.gvt': ('startButton', 'runPermit', 'testLampCommand'),
}


def io_array_initial(name, group_count):
    is_input = name in ('inputBits', 'inputStatus')
    point_comments = INPUT_POINT_COMMENTS if is_input else OUTPUT_POINT_COMMENTS
    union = name in PACKED_ARRAY_NAMES
    member = 'AB' if union else 'BITS'
    member_comment = GLOBAL_COMMENTS[name] + '位'
    byte_member = ', BYTE0:=\x07组字节' if union else ''
    group_comment = GLOBAL_COMMENTS[name] + '组'
    groups = []
    for index in range(group_count):
        notes = EXTENSION_POINT_COMMENTS if index else point_comments
        if is_input and group_count == 2 and index == 0:
            notes = (*notes[:-1], '本体末位')
        points = ', '.join(f'\x07{note}' for note in notes)
        group = '扩展' + group_comment if index else group_comment
        groups.append(f'({member}:=[{points}]\x07{member_comment}{byte_member})\x07{group}')
    return '[' + ', '.join(groups) + ']'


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
        reader.take(13 if kind == 128 else 12)
        size = 0
        if kind == 128:
            assert reader.i() == 128
            element_kind = reader.i()
            size = reader.i()
            if element_kind in (64, 256):
                reader.s()
            reader.take(12)
        fields[name] = ((initial_field, comment_field, size), raw[record_start:reader.p])
    assert reader.p == len(raw)
    return fields


def global_fields(raw):
    return {name: fields for name, (fields, _) in global_records(raw).items()}


def variable_table_names(directory):
    return VARIABLE_TABLES if (directory / '输入变量表.gvt').is_file() else ('变量表.gvt',)


def structure_comment_field(raw, expected_name):
    reader = Reader(raw, 217)
    assert (reader.s(), reader.i(), reader.i()) == (expected_name, 64, 1)
    assert (reader.s(), reader.i(), reader.s()) == ('BOOL[8]', 128, 'bits')
    start = reader.p
    comment = reader.s()
    assert reader.p == len(raw)
    return (comment, start, reader.p)


def check_comments(directory):
    variables = {}
    tables = variable_table_names(directory)
    for filename in tables:
        fields = global_fields((directory / filename).read_bytes())
        if tables is VARIABLE_TABLES:
            assert tuple(fields) == VARIABLE_TABLES[filename], filename
        assert not variables.keys() & fields.keys()
        variables.update(fields)
    expected = GLOBAL_COMMENTS.keys()
    if tables is VARIABLE_TABLES:
        expected = expected - {'groupIndex', 'bitIndex'} | INDEX_COMMENTS.keys()
    assert variables.keys() == expected
    member_fields = [
        structure_comment_field((directory / filename).read_bytes(), Path(filename).stem)
        for filename in MEMBER_COMMENTS
    ]
    empty = sum(not field[0].strip()
                for field in [*(comment for _, comment, _ in variables.values()), *member_fields])
    input_groups = int(variables['inputGroupCount'][0][0])
    output_groups = int(variables['outputGroupCount'][0][0])
    assert input_groups in (1, 2) and output_groups == 1
    pending = []
    for name in IO_ARRAY_NAMES:
        initial, _, size = variables[name]
        expected_size = input_groups if name.startswith('input') else output_groups
        if size != expected_size or initial[0] != io_array_initial(name, size):
            pending.append(name)
    if empty:
        raise ValueError(f'Empty variable or structure comments: {empty}')
    if pending:
        raise ValueError('Missing or different I/O array comments: ' + ', '.join(pending))
    expanded_rows = sum(variables[name][0][0].count('\x07') for name in IO_ARRAY_NAMES)
    print(f'Global variables: {len(variables)}, expanded rows: {expanded_rows}, '
          f'structure members: {len(member_fields)}, empty comments: {empty}')


def refresh_comments(directory):
    updated = {}
    comments = GLOBAL_COMMENTS | INDEX_COMMENTS
    for table_name in variable_table_names(directory):
        table = (directory / table_name).read_bytes()
        fields = global_fields(table)
        for name, ((initial, initial_start, initial_end), (_, start, end), size) in reversed(list(fields.items())):
            table = table[:start] + string(comments[name]) + table[end:]
            if name in IO_ARRAY_NAMES:
                annotated = io_array_initial(name, size)
                # The explicitly saved first output status bit is OFF, matching the default.
                compatible = ('', annotated)
                if name == 'outputStatus':
                    compatible += ('[(BITS:=[OFF])]',)
                if initial not in compatible:
                    raise ValueError(f'Unexpected existing initialization for {name}')
                table = table[:initial_start] + string(annotated) + table[initial_end:]
        updated[table_name] = table
    for filename, desired in MEMBER_COMMENTS.items():
        raw = (directory / filename).read_bytes()
        _, start, end = structure_comment_field(raw, Path(filename).stem)
        updated[filename] = raw[:start] + string(desired) + raw[end:]

    packages = list(directory.glob('*.hcpp'))
    assert len(packages) == 1
    package = packages[0]
    project = package.with_suffix('.hcp')
    root = ET.fromstring(decode_metadata(project.read_bytes()))
    assert root.findtext('GCMModal') == 'H6UA8'
    registered = {entry.findtext('FileName') for entry in root.findall('file')}
    assert registered >= updated.keys() | {'inputMapping.LD', 'testLampLogic.LD', 'outputMapping.LD'}
    archive = Container.load(package)
    for filename, data in updated.items():
        archive.get(filename).data = data
    archive.get(project.name).data = project.read_bytes()
    for filename, data in updated.items():
        (directory / filename).write_bytes(data)
    archive.save(package)
    verified = Container.load(package)
    assert all(verified.get(filename).data == data for filename, data in updated.items())
    check_comments(directory)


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


def partition_variables(directory):
    old_table = '变量表.gvt'
    if (directory / '输入变量表.gvt').exists():
        check_comments(directory)
        return
    original = (directory / old_table).read_bytes()
    variables = global_records(original)
    assert variables.keys() == GLOBAL_COMMENTS.keys()
    assert variables['inputGroupCount'][0][0][0] == '2'
    assert variables['outputGroupCount'][0][0][0] == '1'
    records = {name: record for name, (_, record) in variables.items()}
    records.update({name: scalar(4, name, '0') for name in INDEX_COMMENTS})
    updates = {filename: original[:217] + u32(len(names)) + b''.join(records[name] for name in names)
               for filename, names in VARIABLE_TABLES.items()}

    for direction in ('input', 'output'):
        filename = direction + 'Mapping.LD'
        raw = (directory / filename).read_bytes()
        nodes, end = read_ld(raw)
        assert raw[219:end] == b''.join(encode_node(node) for node in nodes)
        changes = 0
        for node in nodes:
            node['text'], count = re.subn(r'\b(groupIndex|bitIndex)\b',
                                          lambda m: direction + m[0][0].upper() + m[0][1:],
                                          node['text'])
            changes += count
        assert changes == 8, (filename, changes)
        updates[filename] = raw[:219] + b''.join(encode_node(node) for node in nodes) + raw[end:]

    project, = directory.glob('*.hcp')
    package = project.with_suffix('.hcpp')
    root = ET.fromstring(decode_metadata(project.read_bytes()))
    assert root.findtext('GCMModal') == 'H6UA8'
    original_entry, = [entry for entry in root.findall('file') if entry.findtext('FileName') == old_table]
    next_id = max(int(entry.attrib['id']) for entry in root.findall('file')) + 1
    for filename in VARIABLE_TABLES:
        caption = Path(filename).stem
        if filename == '工艺变量表.gvt':
            entry = original_entry
        else:
            entry = deepcopy(original_entry)
            entry.set('id', str(next_id))
            next_id += 1
            root.append(entry)
        entry.find('Caption').text = caption
        entry.find('Alias').text = caption
        entry.find('FileName').text = filename
    root.find('MaxFileID').text = str(next_id - 1)
    updates[project.name] = serialize_metadata(root)

    tree = (directory / 'folder.txt').read_bytes().decode('utf-8-sig')
    old_line = f'\tFILE\t{old_table}'
    assert tree.splitlines().count(old_line) == 1
    new_lines = ('\tFOLDER\t输入输出', '\t\tFILE\t输入变量表.gvt',
                 '\t\tFILE\t输出变量表.gvt', '\tFILE\t工艺变量表.gvt')
    updates['folder.txt'] = tree.replace(old_line, '\r\n'.join(new_lines)).encode('utf-8')

    archive = Container.load(package)
    assert archive.version == 0x0300 and archive.get(old_table).data == original
    archive.members = [member for member in archive.members if member.name != old_table]
    for filename, data in updates.items():
        member = archive.get(filename)
        if member is None:
            archive.members.append(Member(filename.encode('utf-8'), data, archive.version))
        else:
            member.data = data
    with TemporaryDirectory(dir=directory) as staging:
        staged = Path(staging)
        for filename, data in updates.items():
            (staged / filename).write_bytes(data)
        for filename in MEMBER_COMMENTS:
            shutil.copyfile(directory / filename, staged / filename)
        check_comments(staged)
        archive.save(staged / package.name)
        packed = Container.load(staged / package.name)
        assert all(packed.get(name).data == data for name, data in updates.items())
        assert packed.get(old_table) is None

        changed = [directory / name for name in (*updates, package.name, old_table)]
        previous = {path: path.read_bytes() for path in changed if path.exists()}
        try:
            for path in changed[:-1]:
                (staged / path.name).replace(path)
            changed[-1].unlink()
        except OSError:
            for path in changed:
                if path in previous:
                    path.write_bytes(previous[path])
                else:
                    path.unlink(missing_ok=True)
            raise


def register_project(project, routines, structures):
    raw = project.read_bytes()
    xml = decode_metadata(raw)
    assert encode_metadata(xml) == raw
    root = ET.fromstring(xml)
    if root.tag != 'project' or root.findtext('GCMModal') != 'H6UA8':
        raise ValueError('Expected metadata from a blank Easy521 project')
    if root.findtext('ProjPassword') or root.findtext('ProjAuthPD'):
        raise ValueError('Expected an unprotected project template')

    files = {entry.findtext('FileName'): entry for entry in root.findall('file')}
    main_files = {filename for filename, entry in files.items()
                  if entry.findtext('FileType') == '1'}
    if main_files != {'MAIN.LD', 'SBR_001.LD', 'INT_001.LD'}:
        raise ValueError(f'Expected the three default program blocks, got {main_files}')
    next_id = max(int(entry.attrib['id']) for entry in files.values()) + 1
    default_subroutine = files['SBR_001.LD']
    root.remove(default_subroutine)

    def add(template, name, extension, pou_id):
        nonlocal next_id
        entry = deepcopy(template)
        entry.set('id', str(next_id))
        next_id += 1
        entry.find('Caption').text = name
        entry.find('Alias').text = name
        entry.find('FileName').text = name + extension
        entry.find('POUID').text = str(pou_id)
        root.append(entry)
        return entry

    for pou_id, name in enumerate(routines):
        add(default_subroutine, name, '.LD', pou_id)
    for name in structures:
        entry = add(files['变量表.gvt'], name, '.stru', -1)
        entry.find('FileType').text = '31'
    root.find('MaxFileID').text = str(next_id - 1)
    root.find('MaxSubID').text = str(len(routines) - 1)
    for name_node in root.iter('projnameex'):
        if name_node.text == project.stem:
            name_node.text = args.project_name

    encoded = serialize_metadata(root)
    result = ET.fromstring(decode_metadata(encoded))
    assert {entry.findtext('FileName') for entry in result.findall('file')} == (
        files.keys() - {'SBR_001.LD'} | {name + '.LD' for name in routines}
        | {name + '.stru' for name in structures})
    return encoded


def element(kind, text):
    return dict(kind=kind, text=text)


def network(comment, actions, contacts=()):
    return dict(comment=comment, rungs=[dict(
        conditions=[element(0, tag) for tag in contacts],
        actions=[element(kind, operand) for kind, operand in actions],
    )])


def instruction(comment, command, enable='TRUE'):
    return network(comment, [(5, command)], (enable,) if enable else ())


def mapping(direction, start, source, targets):
    pointer = direction + 'Pointer'
    return [
        instruction('取得物理起始指针', f'PTGET {pointer} {start}'),
        instruction('组索引清零', 'MOV K0 groupIndex'),
        instruction('逐组循环', f'FOR {direction}GroupCount', None),
        instruction('位索引清零', 'MOV K0 bitIndex'),
        instruction('每组固定八点', 'FOR K8', None),
        network('同步写入当前位', [(6, target) for target in targets], (source,)),
        network('位索引和指针前进', [(5, 'INC bitIndex'), (5, f'PTINC {pointer}')], ('TRUE',)),
        instruction('结束位循环', 'NEXT', None),
        instruction('组索引前进', 'INC groupIndex'),
        instruction('结束组循环', 'NEXT', None),
    ]


def scalar(kind, name, initial, address=0xffffffff):
    return (u32(kind) * 2 + string(name) + string(initial) + b'\x01\x01\0\0'
            + u32(address) + string((GLOBAL_COMMENTS | INDEX_COMMENTS)[name]) + b'\xff\xfe\xff' + b'\0' * 9)


def array_record(reference, old, old_type):
    reader = Reader((args.io_reference / reference).read_bytes(), 221)
    while reader.p < len(reader.b):
        kind = reader.i()
        assert reader.i() == kind
        symbol = reader.s()
        reader.s()
        reader.take(8)
        reader.s()
        reader.take(13 if kind == 128 else 12)
        if kind == 128:
            assert reader.i() == 128
            element_kind, size = reader.i(), reader.i()
            element_type = reader.s() if element_kind in (64, 256) else ''
            reader.take(12)
        if symbol == old:
            assert (kind, element_kind, size, element_type) == (128, 64, 5, old_type)
            return reader.b[reader.p - 12:reader.p]
    raise ValueError(f'Missing reference variable {old}')


def registered_array(reference, old, name, old_type, new_type, address, size=1):
    tail = array_record(reference, old, old_type)
    return (u32(128) * 2 + string(name) + string(io_array_initial(name, size)) + b'\x01\x01\0\0'
            + u32(address) + string(GLOBAL_COMMENTS[name])
            + b'\xff\xfe\xff' + b'\0' * 10
            + u32(128) + u32(64) + u32(size) + string(new_type) + tail)


def write_structure(directory, name, reference):
    raw = (args.io_reference / reference).read_bytes()
    reader = Reader(raw, 217)
    reader.s()
    assert (reader.i(), reader.i(), reader.s(), reader.i()) == (64, 1, 'BOOL[8]', 128)
    reader.s()
    reader.s()
    (directory / (name + '.stru')).write_bytes(
        raw[:217] + string(name) + u32(64) + u32(1) + string('BOOL[8]')
        + u32(128) + string('bits') + string(MEMBER_COMMENTS[name + '.stru']) + raw[reader.p:])


def write_local_input_module(directory, reference):
    """Use the first DI channel record from a saved AutoShop GL20 configuration."""
    config = directory / 'GL20ModuleCfg.data'
    blank = config.read_bytes()
    template = reference.read_bytes()
    assert len(blank) == 253 and blank[:217] == template[:217]
    assert blank[217:229] == bytes(12)
    # The reference's slot 1 is a four-channel GL20 DI module starting at X10.
    assert template[221:234] == u32(1) + bytes(4) + u32(4) + b'\x0a'
    assert template[234:244] == b'#x10f41011'
    channel = template[254:282]
    assert channel == u32(1) + b'\x03X10' + u32(8) + u32(12) + u32(4) + bytes(8)
    assert template[282:290] == u32(1) + b'\x03X20'
    assert template[386:394] == u32(1) + bytes(4)
    first_slot_order = b'\x01\x00' + u32(1)
    assert template[559:565] == first_slot_order and template[571:] == blank[229:]

    # AutoShop sys/localModule.xml lists GL20-0800END as one 8-bit DI channel.
    channel_count = u32(1)
    module = (template[221:229] + channel_count + b'\x0a#x10f41012'
              + template[244:250] + channel_count + channel + b'\x0cGL20-0800END')
    config.write_bytes(blank[:217] + u32(1) + module + blank[221:229]
                       + first_slot_order + blank[229:])


def main():
    output = args.output.resolve()
    shutil.copytree(args.base, output, ignore=shutil.ignore_patterns(
        'Temp', 'Compile', 'SBR_001.LD', '*.hcpp', '*.hcpBAK', '*.log', '*.prg', '*.tmp'))
    projects = list(output.glob('*.hcp'))
    assert len(projects) == 1
    project = projects[0]
    input_groups = 1
    if args.local_input_reference:
        write_local_input_module(output, args.local_input_reference)
        input_groups = 2

    commands = 'outputCommands[groupIndex].ab[bitIndex]'
    routines = {
        'MAIN': [instruction('采集数字量输入', 'CALL inputMapping'),
                 instruction('执行测试灯逻辑', 'CALL testLampLogic'),
                 instruction('刷新数字量输出', 'CALL outputMapping')],
        'inputMapping': mapping('input', 'X0', '*inputPointer', (
            'inputBits[groupIndex].ab[bitIndex]', 'inputStatus[groupIndex].bits[bitIndex]')),
        'testLampLogic': [
            network('启动按钮', [(6, 'startButton')], ('inputBits[0].ab[0]',)),
            network('运行允许', [(6, 'runPermit')], ('inputBits[0].ab[1]',)),
            network('两条件同时成立时点灯', [(6, 'testLampCommand')], ('startButton', 'runPermit')),
            network('写入测试灯命令', [(6, 'outputCommands[0].ab[0]')], ('testLampCommand',)),
            *[instruction(f'未使用输出位 {bit} 固定关闭', f'RST outputCommands[0].ab[{bit}]')
              for bit in range(1, 8)],
        ],
        'outputMapping': mapping('output', 'Y0', commands, (
            '*outputPointer', 'outputStatus[groupIndex].bits[bitIndex]')),
    }
    header = (output / 'MAIN.LD').read_bytes()[:217]
    for name, networks in routines.items():
        ladder = build_ld(header, networks)
        nodes, _ = read_ld(ladder)
        expected = [part['text'] for net in networks for rung in net['rungs']
                    for part in rung['conditions'] + rung['actions']]
        assert [n['text'] for n in nodes if n['type'] != 12] == expected
        (output / (name + '.LD')).write_bytes(ladder)

    union = '_uBOOL8_UNION_DUT'
    table = output / '变量表.gvt'
    original = table.read_bytes()
    rows = [
        scalar(1024, 'inputPointer', 'NULL'),
        scalar(1024, 'outputPointer', 'NULL'),
        *[scalar(4, name, value) for name, value in (
            ('groupIndex', '0'), ('bitIndex', '0'),
            ('inputGroupCount', str(input_groups)), ('outputGroupCount', '1'))],
        *[scalar(1, name, 'OFF') for name in ('startButton', 'runPermit', 'testLampCommand')],
        registered_array('InPut.gvt', 'InPut_DI', 'inputBits', union, union, 0x021063e0, input_groups),
        registered_array('OutPut.gvt', 'OutPut_DO', 'outputCommands', union, union, 0x02106410),
        registered_array('InPut.gvt', 'DI_X', 'inputStatus', 'DI_X', 'inputGroupStatus', 0x02106440,
                         input_groups),
        registered_array('OutPut.gvt', 'DO_Y', 'outputStatus', 'DO_Y', 'outputGroupStatus', 0x021071e0),
    ]
    table.write_bytes(original[:217] + u32(len(rows)) + b''.join(rows))
    write_structure(output, 'inputGroupStatus', 'DI_X.stru')
    write_structure(output, 'outputGroupStatus', 'DO_Y.stru')

    tree = output / 'folder.txt'
    subroutines = [name for name in routines if name != 'MAIN']
    structures = ['inputGroupStatus', 'outputGroupStatus']
    tree_lines = ['AutoShop', '\t2', 'PROG', 'ROOT', '\tFILE\tMAIN.LD',
                  *[f'\tFILE\t{name}.LD' for name in subroutines], '\tFILE\tINT_001.LD',
                  'VAR', 'ROOT', '\tSTRUROOT\t结构体',
                  *[f'\t\tFILE\t{name}.stru' for name in structures],
                  '\tENUMROOT\t枚举', '\tFILE\tVarList.gdt', '\tFILE\t功能块实例.fbi',
                  '\tFILE\t变量表.gvt', 'FB', 'ROOT', 'FC', 'ROOT', '']
    tree.write_bytes('\r\n'.join(tree_lines).encode('utf-8'))

    metadata = register_project(project, subroutines, structures)
    registered_project = project.with_name(args.project_name + '.hcp')
    if registered_project != project:
        project.rename(registered_project)
    registered_project.write_bytes(metadata)
    project = registered_project

    archive = Container.load(args.archive_template)
    members = [project, *sorted(path for path in output.iterdir() if path.is_file() and path != project)]
    archive.members = [Member(path.name.encode('utf-8'), path.read_bytes(), archive.version)
                       for path in members]
    package = project.with_suffix('.hcpp')
    archive.save(package)
    verified = Container.load(package)
    assert len(verified.members) == len(members)
    assert all(verified.get(path.name).data == path.read_bytes() for path in members)
    if args.local_input_reference:
        partition_variables(output)
    else:
        check_comments(output)
    print(package)


if __name__ == '__main__':
    if args.refresh_comments:
        refresh_comments(args.refresh_comments.resolve())
    elif args.check_comments:
        check_comments(args.check_comments.resolve())
    elif args.partition_variables:
        partition_variables(args.partition_variables.resolve())
    else:
        main()
