import os
import pathlib
import subprocess
import sys
import tempfile

root=pathlib.Path(__file__).parent
frame=b'a'*64+b'\nCOMMIT\n'
# Execute exact admission function in independent process, then exec a fixed
# synthetic effect. No Docker or real persistent volumes are accessed.
child='''import os,sys
from held_state_init import admit
if not admit(0,sys.argv[1],0.5): sys.exit(1)
os.execv('/bin/sh',['/bin/sh','-c','printf effect > "$1"','fixture',sys.argv[2]])
'''
for name, data, expected, hold in [('valid',frame,True,False),('prepare_only',frame[:-7],False,False),('wrong',b'b'+frame[1:],False,False),('extra',frame+b'X',False,False),('held',frame,False,True),('invalid_generation',frame,False,False)]:
    with tempfile.TemporaryDirectory() as d:
        effect=pathlib.Path(d)/'effect'
        p=subprocess.Popen([sys.executable,'-c',child,'bad' if name=='invalid_generation' else 'a'*64,str(effect)],cwd=root,stdin=subprocess.PIPE)
        try:
            p.stdin.write(data)
            p.stdin.flush()
        except BrokenPipeError:
            pass
        if hold:
            assert p.wait(timeout=2)==1 and not effect.exists()
        else:
            p.stdin.close()
            assert p.wait(timeout=2)==(0 if expected else 1)
        assert effect.exists()==expected,(name,p.returncode)
        if expected:
            assert effect.read_text()=='effect'
        print(name,'PASS')
# Actual fixed entrypoint without generation must refuse before effect exec.
p=subprocess.run([sys.executable,str(root/'held_state_init.py')],input=frame,capture_output=True,env={k:v for k,v in os.environ.items() if k!='WINEBOT_INIT_GENERATION'},timeout=2)
assert p.returncode==1 and p.stdout==b'STATE_LAYER_DIAGNOSTIC stage=admission_refused\n'
print('actual_entrypoint_missing_generation PASS')
