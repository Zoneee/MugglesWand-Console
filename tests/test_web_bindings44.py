"""Run the embedded binding editor in an isolated DOM with mocked fetch."""

from pathlib import Path
import subprocess
import unittest

SRC = Path(__file__).resolve().parents[3] / "2.Firmware/MugglesWand-src/src"


class WebBindings(unittest.TestCase):
    def test_real_editor_preserves_pov_and_checks_revision(self):
        web = (SRC / "Service/AP_Web.cpp").read_text()
        data = web[web.index("var MAP_APP_INFO=") : web.index("function processMapResult(line)")]
        js = (
            r"""
const assert=require('node:assert/strict');
class El {
  constructor(){this.elements=[];this.events={};this.classList={add(){},remove(){},toggle(){}}}
  append(...x){this.elements.push(...x)}
  add(x){this.append(x)}
  replaceChildren(){this.elements=[]}
  addEventListener(name,f){this.events[name]=f}
}
const window=new El(), elements={}, document={createElement:()=>new El(),getElementById:k=>elements[k] ||= new El(),querySelectorAll:()=>[]};
const confirm=()=>true; class Option{constructor(name,id){this.name=name;this.id=id}}
let table={revision:3,bindings:Array.from({length:13},(_,id)=>({id,enabled:true,function:{type:'none',parameter:''},light:{type:'pov',params:{asset_id:"builtin.nox",reverse:false,brightness:64}}}))};
let writes=0,conflict=false;
async function fetch(path,opts){
  let value;
  if(path.endsWith('gesture-bindings')){
    if(opts.method==='PUT'){
      writes++;
      const sent=JSON.parse(opts.body);
      assert.equal(sent.device_id,"abcdef123456");
      assert.equal(sent.boot_id,42);assert.equal(sent.expected_revision,3);
      assert.equal(sent.bindings.length,13);
      if(conflict)return {ok:false,status:409};
      table={revision:4,bindings:sent.bindings};
    }
    value=table;
  } else if(path.endsWith('effect-catalog')){
    value={effects:[{type:"pov",editable_params:["asset_id","brightness","reverse"],name:"光绘"}],function_types:["none"]};
  } else if(path.endsWith('pov-catalog')) value={assets:[{id:"builtin.nox",name:"Nox"}]};
  else if(path.endsWith('runtime/status'))value={bindings_revision:3,device_id:"abcdef123456",boot_id:42};
  else value={actual_mode:"recognition"};
  return {ok:true,json:async()=>JSON.parse(JSON.stringify(value))};
}
"""
            + data
            + r"""
(async()=>{
 await requestMapList();
 assert.equal(mapListEl.elements.length,13);
 const card=mapListEl.elements[2];
 assert.match(card.elements[0].textContent,/Nox/);
 const checkbox=card.elements[1].elements[0];checkbox.checked=false;checkbox.events.change();
 assert.equal(writes,0);
 conflict=true;await saveAllMap();assert.ok(bindingDirty);assert.equal(writes,1);
 assert.match(mapStatusEl.textContent,/版本/);
 conflict=false;await saveAllMap();assert.equal(writes,2);assert.equal(table.bindings[2].enabled,false);
 assert.equal(table.bindings[2].light.params.brightness,64);
 assert.equal(bindingDirty,false);
})().catch(e=>{console.error(e);process.exit(1)});
"""
        )
        subprocess.run(["node", "-e", js], check=True, timeout=8)
