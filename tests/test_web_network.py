"""Run the embedded Web Console's actual timers and command paths under Node."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path


class WebNetwork(unittest.TestCase):
    def test_watchdog_and_explicit_mode_switch(self):
        web=(Path(__file__).resolve().parents[3]/"2.Firmware/MugglesWand-src/src/Service/AP_Web.cpp").read_text()
        script=web.split("<script>",1)[1].split("</script>",1)[0]
        node=shutil.which("node")
        if not node:
            self.skipTest("Node required for embedded console")
        subprocess.run([node,"--check"],input=script,text=True,check=True)
        code=script[script.index("var ws=null;"):script.index("function sendGesture()")]
        test=r"""
const vm=require('vm'),assert=require('node:assert/strict');
let now=1000, elements={}, timers=[], clock, ws, commands=[], decision=false;
function element(id){ return elements[id] ||= {classList:{toggle(){}}}; }
class Socket {
  static OPEN=1; static CONNECTING=0; static CLOSED=3;
  constructor(){ws=this;this.readyState=0;}
  send(m){if(m[0]!=='\x01')commands.push(m)}
  close(){this.readyState=3;}
}
let c={WebSocket:Socket,location:{host:'fake'}, Date:{now:()=>now},TextEncoder,
 document:{hidden:false,getElementById:element,querySelector:element,addEventListener(){}},
 window:{addEventListener(){}},clearTimeout(){},confirm:()=>decision,
 setInterval:(f,t)=>{if(t===500)clock=f;},setTimeout:(f,t)=>timers.push([f,t])};
vm.createContext(c);
vm.runInContext(CODE,c);
c.connect();
for(let delay of [1000,2000,4000,8000,8000]){
 now+=8000;clock();assert.equal(c.ws,null);
 const [fn,ms]=timers.shift();assert.equal(ms,delay);fn();
}
ws.readyState=1;ws.onopen();
now+=2000;clock();assert.match(element("ws-status").textContent,/延迟/);
now+=3000;clock();assert.match(element("ws-status").textContent,/暂未响应/);
now+=4334;clock();assert.equal(c.ws,ws);
ws.onmessage({data:"\x01PONG:1:"+now});
now+=12000;clock();assert.equal(c.ws,null);
const [fn,ms]=timers.shift();assert.equal(ms,1000);fn();
ws.readyState=1;ws.onopen();
c.networkState={mode:"ap",configured:false};decision=true;c.switchNetwork();
c.networkState.configured=true;decision=false;c.switchNetwork();assert.equal(commands.length,0);
decision=true;c.switchNetwork();
assert.deepEqual(commands,["network sta"]);ws.onclose();clock();c.retryNow();
assert.equal(timers.length,0);assert.match(element("net-detail").textContent,/家庭 Wi-Fi/);
"""
        subprocess.run([node,"-e","const CODE="+json.dumps(code)+";\n"+test],check=True)
