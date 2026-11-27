"""Browser-side check for the real guest microphone path; synthetic host tone only.
Measures the tone the harness feeds the host-side default source (proving
host-side device selection), enumerates audio inputs (the guest must see one),
and plays toward the guest output (speaker loop proof).
"""
import asyncio
import array
import base64
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import wave as wavemod


def parec_peak(parec, seconds=2.0):
    """Measure the guest microphone directly (cubeb-free relay proof)."""
    p=subprocess.Popen([parec,'--server='+os.environ['PULSE_SERVER'],'--raw',
                        '--format=s16le','--rate=48000','--channels=1','-'],
                       stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    time.sleep(seconds)
    p.terminate()
    data=p.stdout.read(); err=p.stderr.read(); p.wait()
    a=array.array('h'); a.frombytes(data[:len(data)//2*2])
    return ((max((abs(s) for s in a), default=0))/32768.0, len(data),
            p.returncode, err.decode(errors='replace')[:300], os.environ.get('PULSE_SERVER',''))


def paplay_check(paplay, wav):
    """Playback direction through the relay; harness watches the host sink."""
    p=subprocess.Popen([paplay,'--server='+os.environ['PULSE_SERVER'],wav],
                       stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
    time.sleep(2)
    p.terminate()
    return (p.wait(), p.stderr.read().decode(errors='replace')[:300])

SILENT_WAV_B64 = base64.b64encode(_make_silent_wav()).decode() if False else None

PAGE_HEAD='<script>'
PAGE_TAIL='''</script>
<script>
(async()=>{const r={ok:false,steps:[]};
try{
 const pre=(await navigator.mediaDevices.enumerateDevices()).filter(d=>d.kind==='audioinput');
 r.steps.push('enum:'+pre.length);
 const s=await Promise.race([navigator.mediaDevices.getUserMedia({audio:true}),
  new Promise((_,j)=>setTimeout(()=>j(new Error('gum-timeout')),20000))]);
 r.steps.push('gum');
 // WebAudio graphs stay suspended in headless Firefox (no user activation),
 // so capture through the media stack and decode offline instead.
 const rec=new MediaRecorder(s); const chunks=[];
 rec.ondataavailable=e=>chunks.push(e.data);
 const stopped=new Promise(ok=>rec.onstop=ok);
 rec.start();
 await new Promise(ok=>setTimeout(ok,2500));
 rec.stop(); await stopped;
 r.steps.push('recorded:'+chunks.reduce((n,c)=>n+c.size,0));
 const ab=await new Blob(chunks).arrayBuffer();
 const actx=new AudioContext();
 const audio=await actx.decodeAudioData(ab);
 let sum=0,n=0;
 for(let ch=0;ch<Math.min(1,audio.numberOfChannels);ch++){
  const d=audio.getChannelData(ch);
  for(let i=0;i<d.length;i++){sum+=d[i]*d[i];n++;}
 }
 r.rms=Math.sqrt(sum/Math.max(1,n));
 // Output path: an element plays toward the guest output; the harness
 // observes whether the host synthetic sink ever receives it.
 try{
  const el=new Audio('data:audio/wav;base64,'+WAVB64);
  el.loop=true; await el.play(); r.steps.push('playing');
 }catch(e){r.steps.push('play-blocked:'+e.name);}
 const post=(await navigator.mediaDevices.enumerateDevices()).filter(d=>d.kind==='audioinput');
 r.ok=true; r.ctxFinal=actx.state;
 r.inputsBefore=pre.length; r.inputsAfter=post.length;
 r.labels=post.map(d=>d.label); r.label=s.getAudioTracks()[0].label;
}catch(e){r.error=String(e&&e.message||e.name);}
fetch('/result',{method:'POST',body:JSON.stringify(r)});})();</script>'''

def silent_wav_b64():
    buf=io.BytesIO()
    with wavemod.open(buf,'w') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(48000)
        w.writeframes(bytes([128,0])*24000)  # 0.5 s of silence
    return base64.b64encode(buf.getvalue()).decode()

async def main():
    result=asyncio.get_running_loop().create_future()
    # Relay proof first: capture the guest microphone with a plain libpulse
    # client, no browser involved, then the playback direction.
    peak, nbytes, rc, err, srv = parec_peak(sys.argv[2])
    play_rc, play_err = paplay_check(sys.argv[3], 'tone.wav')
    page=(PAGE_HEAD+"const WAVB64='"+silent_wav_b64()+"';"+PAGE_TAIL).encode()
    async def http(reader,writer):
        try:
            headers=await reader.readuntil(b'\r\n\r\n')
            if headers.startswith(b'POST /result '):
                n=next(int(l.split(b':',1)[1]) for l in headers.split(b'\r\n') if l.lower().startswith(b'content-length:'))
                assert n<65536
                data=json.loads(await reader.readexactly(n))
                if not result.done():result.set_result(data)
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\nContent-Length: '+str(len(page)).encode()+b'\r\n\r\n'+page)
            await writer.drain()
        finally:writer.close()
    server=await asyncio.start_server(http,'127.0.0.1',0)
    with tempfile.TemporaryDirectory(dir='/dev/shm',prefix='mic-browser-') as tmp:
        profile=Path(tmp)
        (profile/'user.js').write_text('''user_pref("media.navigator.permission.disabled",true);
user_pref("media.autoplay.default",0);
user_pref("gfx.bundled-fonts.activate",0);
user_pref("browser.aboutwelcome.enabled",false);
user_pref("browser.startup.homepage_override.mstone","ignore");
''')
        env=dict(os.environ,HOME=tmp,TMPDIR='/dev/shm',XDG_CACHE_HOME=tmp+'/cache')
        with open('mic-browser.log','w') as log:
            p=subprocess.Popen([sys.argv[1],'--headless','--no-remote','--profile',tmp,
                'http://127.0.0.1:'+str(server.sockets[0].getsockname()[1])],env=env,stdout=log,stderr=log)
            try:
                data=await asyncio.wait_for(result,180)
                data['parecPeak']=peak; data['parecBytes']=nbytes
                data['parecRc']=rc; data['parecErr']=err; data['guestPulseServer']=srv
                data['paplayRc']=play_rc; data['paplayErr']=play_err
                print('MIC_BROWSER_RESULT',json.dumps(data),flush=True)
                Path('result.json').write_text(json.dumps(data))
            finally:
                p.terminate()
                try:p.wait(timeout=5)
                except subprocess.TimeoutExpired:p.kill();p.wait()
    assert data['ok'], data
    # The plain-pulse client must hear the tone (relay proof), then the browser
    # too, and the guest must see exactly one input device.
    assert data['parecPeak']>0.01, data
    assert data['rms']>0.01, data
    assert data['inputsAfter']==1, data
    print('PASS: guest microphone carries the host-side selected source; one input device')

asyncio.run(main())
