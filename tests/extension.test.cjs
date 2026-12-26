// Run the shipped service worker against a fake browser and loopback transport.
const test = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { runInNewContext } = require('node:vm');
const { createHmac, webcrypto } = require('node:crypto');

function scenario(settings={}, opts={}) {
  const posted=[], cancelled=[], reads=[];
  let listener;
  const token="test-token-only";
  const chrome = {
    storage:{local:{get:async defaults=>({...defaults, pairingToken:token,...settings})}},
    downloads:{
      cancel:async id=>cancelled.push(id),
      onDeterminingFilename:{addListener:fn=>{listener=fn;}}
    },
    cookies:{getAll:async ({url})=>{reads.push(url);return [{name:"demo",value:"test-value"}];}},
    permissions:{contains:async ()=>true}
  };
  async function fetch(url, request) {
    if (url.includes('/proof/')) {
      const nonce=url.split('/').pop();
      const session="1".repeat(64);
      const proof=createHmac("sha256",opts.invalid ? "different" : token).update("server:"+nonce+":"+session).digest("hex");
      return {ok:true,json:async()=>({proof,session})};
    }
    posted.push(JSON.parse(request.body));
    if (opts.lost && posted.length===1) throw new Error('response lost');
    return {ok:!opts.reject,json:async()=>({status:'queued'})};
  }
  const script=name=>readFileSync(join(__dirname,'..','extension',name+'.js'),'utf8');
  runInNewContext(script('pairing')+'\n'+script('background'),{
    chrome,fetch,crypto:webcrypto,URL,AbortSignal,TextEncoder,importScripts:()=>{}
  });
  return {posted,cancelled,reads,trigger:(item={})=>new Promise(resolve=>{
    assert.equal(listener({id:5,filename:"file.zip",url:"https://cdn.example/file.zip",fileSize:2**26,...item},resolve),true);
  })};
}

test('private sites require opt-in and retry preserves request ID',async()=>{
  const s=scenario({}, {lost:true});await s.trigger();
  assert.equal(s.posted.length,2);
  assert.equal(s.posted[0].requestId,s.posted[1].requestId);
  assert.deepEqual(s.reads,[]);
  assert.deepEqual(s.cancelled,[5]);
  const signed=scenario({authorized:["cdn.example"]}); await signed.trigger();
  assert.equal(signed.posted[0].cookies,'demo=test-value');
  assert.equal(signed.posted[0].allowCredentials,true);
});
test('unpaired app and rejected downloads leave browser in control',async()=>{
  for(const opts of [{invalid:true},{reject:true}]){
    const s=scenario({},opts);await s.trigger();
    assert.equal(s.posted.length,opts.invalid ? 0 : 1);
    assert.deepEqual(s.cancelled,[]);
  }
});
test('site, size and private browsing controls',async()=>{
  const s=scenario({excluded:['other.example']});
  await s.trigger({incognito:true});
  await s.trigger({fileSize:2048});
  await s.trigger({finalUrl:'https://other.example/file.zip'});
  assert.equal(s.posted.length,0);
  await s.trigger({filename:'archive.7z.002',fileSize:2048});
  assert.equal(s.posted.length,1);
});
