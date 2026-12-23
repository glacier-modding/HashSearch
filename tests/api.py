"""Exercise the native server and real DB builder with a small deterministic snapshot."""
import concurrent.futures
import csv
import http.client
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from build_database import build

EXE = Path(sys.argv[1]).resolve()
A, B, C = [f'{i:016X}' for i in [10,11,12]]


def fixture(tmp):
    def save(name, value):
        (tmp/(name+'.json')).write_text(json.dumps(value))
    (tmp/'resources').mkdir()
    (tmp/'paths').mkdir()
    save('versions',[dict(game='h1',version='1.1.2'),dict(game='h2',version=None)])
    save('builds',[dict(versionId=0,storefront='steam',manifestId='11',resourcePackages=[0]),
                   dict(versionId=1,storefront='steam',manifestId='22',depotId=44,resourcePackages=[1],releaseIds=[0,1])])
    save('chunks',[dict(name='chunk0.rpkg',locationKey='chunk0'),dict(name='dlc8patch1.rpkg',locationKey='dlc8')])
    save('resource_packages',[[0,2,0],[1,2,1]])
    save('resource_package_sets',[[0],[1],[0,1]])
    save('locations',{'h2':{'dlc8':{'location':['Miami']}}})
    save('resources/TEMP',{A:0,B:2,C:1})
    save('resources/DEL',{A:1})
    save('elusive_targets',[dict(codename='Mint Julep',name='The Congressman',location='Sapienza')])
    save('releases',[dict(game='h2',version='2.0.0',steamManifestId='55'),
                     dict(game='h2',version='2.0.0',variant='hotfix.1',steamManifestId='66',elusiveTargetIds=[0])])
    save('paths/TEMP',[dict(hash=A,path='Foo%_a,"b"'),dict(hash=B,path='[[assembly:/test_100%/Mint_Julep].fx].pc_mate',dynamicResource=True)])
    build(tmp,tmp/'site.db',tmp)


class Api(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        fixture(directory)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0))
            cls.port=sock.getsockname()[1]
        proc=subprocess.Popen([str(EXE),str(directory/'site.db'),'127.0.0.1',str(cls.port)])
        cls.addClassCleanup(proc.wait)
        cls.addClassCleanup(proc.terminate)
        for _ in range(100):
            if proc.poll() is not None:
                raise RuntimeError('Server failed to start')
            try:
                if cls.get('/health')[0]==200:
                    return
            except OSError:
                time.sleep(.05)
        raise RuntimeError('Startup timeout')

    @classmethod
    def get(cls,url):
        conn=http.client.HTTPConnection('127.0.0.1',cls.port,timeout=10)
        try:
            conn.request('GET',url)
            res=conn.getresponse()
            return res.status,res.read().decode()
        finally:
            conn.close()

    def query(self,route='search',**params):
        code,text=self.get('/api/'+route+'?'+urlencode(params,doseq=True))
        self.assertEqual(code,200,text[:200])
        return json.loads(text)

    def test_api_only(self):
        self.assertEqual(self.get('/')[0],404)
        self.assertEqual(self.get('/app.js')[0],404)
        self.assertEqual(self.get('/site.db')[0],404)
        self.assertEqual(self.query('catalog')['dynamicCount'],1)
        for route in ['builds','versions','locations','stats','targets','packages','linked','chunks','releases']:
            self.assertEqual(self.query(route), self.query('catalog')[route])

    def test_page(self):
        page=self.query(offset=1,limit=1)
        self.assertEqual(page['total'],3)
        self.assertEqual(page['results'][0]['hash'],B)
        self.assertEqual(self.query(offset=9)['results'],[])
        self.assertEqual(self.query(limit=0)['total'],3)

    def test_filters(self):
        self.assertEqual(self.query(game='h2',location='Miami',version='2.0.0',kind='patch')['total'],2)
        self.assertEqual(self.query(release='h2 2.0.0 (hotfix 1)',known='no')['total'],1)
        self.assertEqual(self.query(release='h2 2.0.0',type=['TEMP','TBLU'])['total'],2)
        self.assertEqual(self.query(release='h1 2.0.0')['total'],0)
        self.assertEqual(self.query(build=0,archive='dlc8patch1.rpkg')['total'],0)
        self.assertEqual(self.query(package=1,exclusive='multi')['total'],1)
        self.assertEqual(self.query(kind='dlc',store='steam',location_key='dlc8')['total'],2)
        self.assertEqual(self.query(status='DEL')['total'],1)
        self.assertEqual(self.query(dynamic='yes',et='Mint Julep')['total'],1)

    def test_tree(self):
        root = self.query('tree')
        self.assertEqual(root['total'], 3)
        self.assertEqual(root['folders'], [
            {'name': 'assembly:', 'folder': 'assembly:/', 'count': 1},
            {'name': 'Unknown paths', 'folder': 'unknown', 'count': 1},
        ])
        self.assertEqual(root['results'][0]['hash'], A)
        self.assertEqual(self.query('tree', offset=1, limit=1)['folders'][0]['folder'], 'unknown')
        child = self.query('tree', folder='assembly:/', game='h2', dynamic='yes')
        prefix = child['folders'][0]['folder']
        self.assertEqual(prefix, 'assembly:/test_100%/')
        self.assertEqual(self.query('tree', folder=prefix, q='mint')['results'][0]['hash'], B)
        self.assertEqual(self.query('tree', folder=prefix, known='no')['total'], 0)
        self.assertEqual(self.query('tree', folder='unknown')['results'][0]['hash'], C)
        self.assertEqual(self.query('tree', folder='unknown', status='DEL')['results'][0]['hash'], A)
        self.assertEqual(self.get('/api/tree?folder=bad')[0], 400)

    def test_lookup(self):
        self.assertEqual(self.query('resources/temp/'+B.lower())['resourcePackages'],[0,1])
        self.assertEqual(self.get('/api/resources/TEMP/FFFFFFFFFFFFFFFF')[0],404)
        self.assertEqual(self.query(q='%_')['total'],1)
        self.assertEqual(self.query(q='mint_julep')['total'],1)
        self.assertEqual(self.query(q='x% OR 1=1')['total'],0)

    def test_text_search(self):
        # Explicit status uses the SQL path for comparison.
        for term in ['MiNt', 'Foo%_', '"b"', '0b.te', '.temp', 'missing', 'tempfoo']:
            with self.subTest(term=term):
                self.assertEqual(self.query(q=term), self.query(q=term, status='present'))

        page = self.query(q='.temp', type=['TEMP', 'TBLU'], offset=1, limit=1)
        self.assertEqual(page['total'], 3)
        self.assertEqual([row['hash'] for row in page['results']], [B])
        self.assertEqual(self.query(q='temp', limit=0)['results'], [])
        self.assertEqual(self.query(q='temp', type='TBLU')['total'], 0)
        self.assertEqual(self.query(q='temp', known='no')['total'], 1)
        self.assertEqual(self.query(q='temp', game='h2')['total'], 2)
        self.assertEqual(self.query(q='.DEL')['total'], 0)
        self.assertEqual(self.query(q=A.lower())['total'], 1)
        self.assertEqual(self.query(q='tempfoo')['total'], 0)

    def test_diff(self):
        for mode,h in [('add',C),('lost',A),('same',B),('del',A)]:
            self.assertEqual(self.query('compare',a=0,b=1,mode=mode)['results'][0]['hash'],h)

    def test_csv(self):
        status,body=self.get('/api/export?package=0')
        rows=list(csv.reader(io.StringIO(body)))
        self.assertEqual(status,200)
        self.assertEqual(len(rows),3)
        self.assertEqual(rows[1],[A,'TEMP','Foo%_a,"b"','0'])

    def test_errors(self):
        for path in ('search?limit=251','search?offset=-1','compare?mode=add&a=0&b=99','compare','search?known=abc'):
            self.assertEqual(self.get('/api/'+path)[0],400)

    def test_concurrent(self):
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            self.assertEqual(list(pool.map(lambda i:self.query(package=i%2)['total'],range(32))),[2]*32)


if __name__=='__main__':
    unittest.main(argv=sys.argv[:1],verbosity=2)
