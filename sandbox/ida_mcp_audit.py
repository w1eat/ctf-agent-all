import asyncio, json, shutil, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.solver_mcp import SolverMcpGateway, AnalysisFile, ChallengeAnalysis

async def main():
    root = Path('sandbox/ida_mcp_audit').resolve()
    root.mkdir(parents=True, exist_ok=True)
    binary = root / 'libbarrage_fresh.so'
    shutil.copyfile('sandbox/liveshop/libbarrage.so', binary)
    gateway = SolverMcpGateway('solver-mcp.local.json')
    try:
        if not await gateway._connect('ida'):
            print('CONNECT ERROR', gateway.connections['ida'].error); return
        print('CONNECTED', flush=True)
        item = AnalysisFile('audit-file', binary.name, binary, gateway._sha256(binary), 'binary')
        analysis = ChallengeAnalysis('audit', root, root, files={item.file_id:item})
        gateway._challenges['audit'] = analysis
        await gateway._prepare_ida(analysis, item)
        print('PREPARE', item.ida_state, item.error, flush=True)
        if item.ida_state != 'ready': return
        tools = (await gateway.list_analysis_tools('audit'))['tools']
        (root/'inventory.json').write_text(json.dumps(tools, ensure_ascii=False, indent=2), encoding='utf8')
        a='0x2590'
        cases={
          'server_health':{}, 'lookup_funcs':{'queries':a}, 'int_convert':{'inputs':{'text':'42'}},
          'list_funcs':{'queries':{'count':5}}, 'func_query':{'queries':{'count':5}},
          'list_globals':{'queries':{'count':5}}, 'entity_query':{'queries':{'kind':'strings','count':5}},
          'imports':{'offset':0,'count':5}, 'imports_query':{'queries':{'count':5}},
          'find_regex':{'pattern':'LiveShop'}, 'search_text':{'pattern':'RET','limit':1},
          'decompile':{'addr':a}, 'disasm':{'addr':a,'max_instructions':5},
          'func_profile':{'queries':{'addr':a}}, 'analyze_batch':{'queries':{'addr':a}},
          'xrefs_to':{'addrs':a}, 'xref_query':{'queries':{'addr':a}},
          'callees':{'addrs':a}, 'find_bytes':{'patterns':'FF 43 00 D1','limit':2},
          'basic_blocks':{'addrs':a}, 'find':{'type':'string','targets':'LiveShop','limit':2},
          'insn_query':{'queries':{'func':a,'count':5}}, 'export_funcs':{'addrs':a},
          'callgraph':{'roots':a,'max_depth':1}, 'get_bytes':{'regions':{'addr':a,'size':4}},
          'get_int':{'queries':{'addr':a,'ty':'u32le'}}, 'get_string':{'addrs':'0x6f0'},
          'get_global_value':{'queries':'0x798'}, 'declare_type':{'decls':'struct audit_struct { int field; };'},
          'xrefs_to_field':{'queries':{'struct':'audit_struct','field':'field'}},
          'read_struct':{'queries':{'addr':'0x798','struct':'audit_struct'}},
          'search_structs':{'filter':'audit_struct'}, 'type_query':{'queries':{'filter':'audit_struct'}},
          'type_inspect':{'queries':{'name':'audit_struct'}}, 'infer_types':{'addrs':a},
          'add_bookmark':{'addr':a,'name':'audit'}, 'set_comments':{'items':{'addr':a,'comment':'audit'}},
          'append_comments':{'items':{'addr':a,'comment':'audit append'}},
          'rename':{'batch':{'func':{'addr':a,'name':'audit_func'}}},
          'stack_frame':{'addrs':a}, 'survey_binary':{'detail_level':'minimal'},
          'analyze_function':{'addr':a}, 'analyze_component':{'addrs':a},
          'trace_data_flow':{'addr':a,'max_depth':1}, 'make_signature':{'addrs':a},
          'make_signature_for_function':{'addrs':a}, 'make_signature_for_range':{'start':a,'end':'0x25a0'},
          'find_xref_signatures':{'addrs':'0x798'}, 'idb_save':{},
          'patch':{'patches':{'addr':'0x798','data':'00'}},
          'put_int':{'items':{'addr':'0x799','ty':'u8','value':'0'}},
          'enum_upsert':{'queries':{'name':'audit_enum','members':{'name':'AUDIT_VALUE','value':1}}},
          'set_type':{'edits':{'addr':'0x798','ty':'int'}},
          'type_apply_batch':{'batch':{'edits':{'addr':'0x79c','ty':'int'}}},
          'patch_asm':{'items':{'addr':a,'asm':'nop'}},
          'define_func':{'items':{'addr':a}}, 'define_code':{'items':{'addr':a}},
          'undefine':{'items':{'addr':'0x798','size':4}}, 'force_recompile':{'items':{'addr':a}},
          'set_op_type':{'items':{'addr':'0x2594','op_n':2,'kind':'offset'}},
          'make_data':{'items':{'addr':'0x798','type':'int','name':'audit_data','delete_existing':True}},
          'declare_stack':{'items':{'addr':a,'offset':'-0x8','name':'audit_var','ty':'int'}},
          'delete_stack':{'items':{'addr':a,'name':'audit_var'}},
        }
        results={}
        for tool in tools:
            name=tool['name']
            if name not in cases:
                print('SKIPPED',name,flush=True); continue
            try:
                result=await asyncio.wait_for(gateway.call_analysis_tool('audit','ida',name,cases[name],item.file_id),timeout=30)
            except Exception as e:
                result={'ok':False,'error':repr(e)}
            results[name]={'args':cases[name],**result}
            print(name, 'OK' if result.get('ok') else 'ERROR', str(result.get('error',''))[:250],flush=True)
        (root/'results.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf8')
    finally:
        await gateway.close()

asyncio.run(main())
