import { EventEmitter, once } from 'node:events';
import { createServer as httpServer } from 'node:http';
import { createServer as socketServer } from 'node:net';
import { spawn } from 'node:child_process';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';

const root=resolve(import.meta.dirname,'../..');
const python=join(root,'.venv/bin/python');
export function createApp({pool,origin,secureCookies=false,runtimeEnabled=false}) {
 const app=new EventEmitter();let process,port;
 app.listening=false;
 app.address=()=>({port});
 app.listen=async()=>{
  try {
   const reservation=httpServer();reservation.listen(0,'127.0.0.1');await once(reservation,'listening');port=reservation.address().port;await new Promise(resolve=>reservation.close(resolve));
   process=spawn(python,['-m','backend'],{cwd:root,env:{...globalThis.process.env,DATABASE_SCHEMA:pool.schema,PORT:String(port),HOST:'127.0.0.1',APP_ORIGIN:origin,COOKIE_SECURE:String(secureCookies),RUNTIME_ENABLED:String(runtimeEnabled),HM_TEST_NO_WORKER:'true'},stdio:['ignore','ignore','pipe']});
   let errors='';process.stderr.on('data',data=>{errors+=data;});
   for(let i=0;i<150;i++){
    if(process.exitCode!==null)throw new Error('Python service could not start: '+errors);
    try{const r=await fetch(`http://127.0.0.1:${port}/api/health`);if(r.ok){app.listening=true;app.emit('listening');return;}}catch{}
    await new Promise(resolve=>setTimeout(resolve,50));
   }
   process.kill('SIGTERM');throw new Error('Python readiness timeout: '+errors);
  }catch(error){app.emit('error',error);}
 };
 app.close=callback=>{
  app.listening=false;
  if(!process||process.exitCode!==null){callback?.();return;}
  process.once('exit',()=>callback?.());process.kill('SIGTERM');
 };
 return app;
}

export function createRuntimeWorker({pool,runtime}) {
 let directory,server,process,ready,closing=false;
 const pending=[];let buffer='';
 async function start(){
  directory=await mkdtemp(join(tmpdir(),'hm-python-'));
  const path=join(directory,'runtime.sock');
  server=socketServer(connection=>{
   let buffer='';connection.on('error',()=>{});
   connection.on('data',async chunk=>{
    buffer+=chunk;if(!buffer.includes('\n'))return;
    const payload=JSON.parse(buffer);buffer='';
    try {connection.end(JSON.stringify(await runtime.call(payload))+'\n');}
    catch(error){connection.end(JSON.stringify({ok:false,error:{code:(error.code||'CONTROLLER_UNAVAILABLE').replace(/^HOST_/,'').toLowerCase(),message:'test runtime rejected'}})+'\n');}
   });
  });
  server.listen(path);await once(server,'listening');
  process=spawn(python,['-m','backend.test_worker'],{cwd:root,env:{...globalThis.process.env,DATABASE_SCHEMA:pool.schema,HM_TEST_RUNTIME_SOCKET:path},stdio:['pipe','pipe','pipe']});
  let errors='';process.stderr.on('data',chunk=>{errors+=chunk;});
  process.stdout.on('data',chunk=>{buffer+=chunk;while(buffer.includes('\n')){const at=buffer.indexOf('\n');const line=buffer.slice(0,at);buffer=buffer.slice(at+1);const current=pending.shift();try{const result=JSON.parse(line);if(result.ok)current?.resolve();else current?.reject(new Error('Python drain failed'));}catch(error){current?.reject(error);}}});
  process.on('exit',code=>{if(!closing)for(const current of pending.splice(0))current.reject(new Error(`Python worker stopped (${code}): ${errors}`));});
 }
 return {
  async drain(){ready??=start();await ready;return new Promise((resolve,reject)=>{pending.push({resolve,reject});process.stdin.write('{"command":"drain"}\n');});},
  async close(){closing=true;if(ready)await ready;if(process&&process.exitCode===null){const done=once(process,'exit');process.stdin.end();await done;}if(server)await new Promise(resolve=>server.close(resolve));if(directory)await rm(directory,{recursive:true,force:true});},
 };
}
