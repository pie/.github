"""Runs reset.sh against a stand-in `gh`. Exit 0 only if every case passes."""
import json,subprocess,os,sys,tempfile,concurrent.futures as cf
D=os.path.dirname(os.path.abspath(__file__)); S=D+'/../../actions/reset-release-branches/reset.sh'; TMP=tempfile.TemporaryDirectory()
ev=lambda t,o='next-release':{'createdAt':t,'oldBase':o,'newBase':'production'}
pr=lambda n,*e:{'number':n,'timelineItems':{'nodes':list(e)}}
P='p'*40;V='v'*40;M='2026-12-22T14:30:46Z'
PRS=[pr(1,ev('2026-12-22T14:30:49Z')),pr(2),pr(3,ev('2026-11-26T18:42:57Z')),pr(4,ev('2026-12-22T14:30:50Z','feature/x'))]
def run(name,refs,deploy='dev.yaml',default='production',wait='',**k):
    prs=json.loads(json.dumps(PRS).replace('production',default))
    st=f'{TMP.name}/{name}.json'; json.dump(dict(default=default,refs=refs,prs=prs,log=[],moved=[],**k),open(st,'w'))
    r=subprocess.run(['bash',S],capture_output=True,text=True,env={**os.environ,'PATH':D+'/stubs:'+os.environ['PATH'],'STATE':st,'REPO':'pie/x','MERGED_AT':M,'DEPLOY':deploy,'MERGE_SHA':'m'*40,'WAIT_FOR':wait,'WAIT':'0','GITHUB_STEP_SUMMARY':'/dev/null'})
    return name,r,json.load(open(st))
base=lambda:{'production':P,'next-release':'n'*40,'review':V}
B='b'*40
mb=lambda:{'main':P,'next-release':'n'*40,'review':V}
cases={
 'main_default':(dict(refs=mb(),default='main',del_after=2),lambda r,s:r.returncode==0 and s['refs']=={'main':P,'next-release':P,'review':P} and s['moved']==[1]),
 'main_with_old_production':(dict(refs={**mb(),'production':'o'*40},default='main',del_after=2),lambda r,s:s['refs']['next-release']==P and s['refs']['review']==P and s['refs']['production']=='o'*40),
 'version_bump':(dict(refs=mb(),default='main',del_after=2,wait='release.yml',runs=['missing','running','running','success']),lambda r,s:r.returncode==0 and s['refs']['next-release']==B and s['refs']['review']==B),
 'bump_failed':(dict(refs=mb(),default='main',del_after=2,wait='release.yml',runs=['running','failure']),lambda r,s:r.returncode==0 and s['refs']['next-release']==P and 'did not finish cleanly (failure)' in r.stdout),
 'bump_never_ran':(dict(refs=mb(),default='main',del_after=2,wait='release.yml',runs=['missing']),lambda r,s:r.returncode==0 and s['refs']['next-release']==P and '(missing)' in r.stdout),
 'normal':(dict(refs=base(),del_after=3),lambda r,s:r.returncode==0 and s['refs']=={'production':P,'next-release':P,'review':P} and s['moved']==[1] and V in r.stdout and any(l.startswith('workflow run dev.yaml') for l in s['log'])),
 'still_there':(dict(refs=base()),lambda r,s:r.returncode==0 and s['refs']['next-release']=='n'*40 and s['refs']['review']==P),
 'no_review':(dict(refs={'production':P},deploy=''),lambda r,s:r.returncode==0 and 'review' not in s['refs'] and s['refs']['next-release']==P and not any(l.startswith('workflow') for l in s['log'])),
 'review_missing_but_deployed':(dict(refs={'production':P}),lambda r,s:r.returncode==0 and s['refs']['review']==P and sum(l.startswith('workflow run dev.yaml') for l in s['log'])==1),
 'review_already_matches':(dict(refs={'production':P,'next-release':P,'review':P}),lambda r,s:r.returncode==0 and s['refs']['review']==P and not any('-X DELETE' in l for l in s['log']) and sum(l.startswith('workflow run dev.yaml') for l in s['log'])==1),
 'review_never_created':(dict(refs=base(),del_after=1,drop=9),lambda r,s:r.returncode==1 and 'run this again' in r.stdout and not any(l.startswith('workflow') for l in s['log'])),
 'no_deploy':(dict(refs=base(),del_after=1,deploy=''),lambda r,s:r.returncode==0 and s['refs']['review']==P and not any(l.startswith('workflow') for l in s['log'])),
 'dropped_once':(dict(refs=base(),del_after=1,drop=2),lambda r,s:r.returncode==0 and s['refs']['review']==P),
 'github_down':(dict(refs=base(),down=True),lambda r,s:r.returncode!=0 and s['refs']==base() and not s['moved']),
 'pr_fails':(dict(refs=base(),del_after=1,badpr=1),lambda r,s:r.returncode==1 and s['refs']['review']==P and 'by hand' in r.stdout),
}
with cf.ThreadPoolExecutor(4) as x: out=list(x.map(lambda n:run(n,**cases[n][0]),cases))
bad=0
for n,r,s in out:
    ok=cases[n][1](r,s); print('PASS' if ok else 'FAIL',n)
    bad+=not ok
    if not ok: print(r.returncode,r.stdout,r.stderr[-600:],s['refs'],s['moved'])
sys.exit(bool(bad))
