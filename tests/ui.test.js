const assert=require("node:assert/strict");
const test=require("node:test");
const vm=require("node:vm");
const fs=require("node:fs");
const source=fs.readFileSync(require("node:path").join(__dirname,"../trinity/web/app.js"),"utf8");
function boot(){
  const elements=new Map();
  const stub=()=>({hidden:false,innerHTML:"",textContent:"",value:"",classList:{add(){},remove(){},toggle(){}},addEventListener(){},showModal(){},close(){}});
  const document={getElementById(id){if(!elements.has(id))elements.set(id,stub());return elements.get(id)},querySelectorAll(){return []},querySelector(){return null}};
  const ctx=vm.createContext({document,console,setInterval(){},fetch:async()=>({ok:true,json:async()=>[]}),Date,JSON,Math,Number,String,Error});
  vm.runInContext(source,ctx);
  return {ctx,elements,eval:x=>vm.runInContext(x,ctx)};
}
test("offline configured nodes do not invent telemetry; escape untrusted data",()=>{
  const b=boot();
  b.eval('token="test"; nodes=[{id:"host",role:"Host",label:"<img src=x onerror=alert(1)>",online:false,inventory:{},telemetry:{cpu_percent:88},profiles:[]}]; render()');
  const html=b.elements.get("content").innerHTML;
  assert.ok(html.includes("offline"));
  assert.ok(html.includes("&lt;img"));
  assert.ok(!html.includes("<img src=x"));
  assert.ok(!html.includes("88%"));
});
test("all dashboard tabs render with empty live state",()=>{
  const b=boot();
  b.eval('token="test"; nodes=[]; jobs=[];logs=[]');
  for(const tab of ["overview","nodes","jobs","network","ai","logs","displays"]){
    b.eval('tab='+JSON.stringify(tab)+';render()');
    assert.ok(b.elements.get("content").innerHTML.length>50);
  }
});
test("stale control connection suppresses previously online status",()=>{
  const b=boot();
  b.eval('token="test"; refreshError=true; nodes=[{id:"host",role:"Host",label:"Host",online:true,inventory:{},telemetry:{cpu_percent:99},profiles:[]}];render()');
  const html=b.elements.get("content").innerHTML;
  assert.ok(html.includes("unknown"));
  assert.ok(!html.includes("99%"));
});

test("monitor inventory and paired device labels render safely",()=>{
  const b=boot();b.eval('token="test";tab="displays";nodes=[{id:"device-1",label:"<script>",online:true,inventory:{monitors:[{name:"Monitor A",width:1920,height:1080,primary:true,x:0,y:0}]}}];render()');
  assert.ok(b.elements.get("content").innerHTML.includes("1920 × 1080"));assert.ok(!b.elements.get("content").innerHTML.includes("<script>"));
});
test("NVIDIA readings stay on the discrete GPU",()=>{
 const b=boot();
 const html=b.eval('gpuCards({gpus:[{name:"Intel HD 630"},{name:"GTX 1060"}]},{gpus:[{name:"GTX 1060",temperature_c:50}]},true)');
 assert.ok(html.indexOf("50 °C")>html.indexOf("GTX 1060"));
 assert.equal(html.split("50 °C").length,2);
});
test("private observations deduplicate MACs and suppress known IPs",()=>{
 const b=boot();
 const html=b.eval('nodes=[{label:"Host",online:true,inventory:{lan:{local:["10.0.0.1"],peers:[{mac:"a",ip:"10.0.0.1"},{mac:"b",ip:"10.0.0.2"},{mac:"b",ip:"10.0.0.2"}]}}}];devices()');
 assert.ok(!html.includes("10.0.0.1"));
 assert.equal(html.split("10.0.0.2").length,2);
});
