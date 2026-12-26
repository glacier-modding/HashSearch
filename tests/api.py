"""Exercise the native server and real DB builder with a small deterministic snapshot."""
import concurrent.futures
import csv
import http.client
import io
import os
import json
from pathlib import Path
import socket
import sqlite3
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


class Server(unittest.TestCase):
    make_fixture = staticmethod(fixture)

    @staticmethod
    def environment(directory):
        return dict(os.environ, HASHSEARCH_MEDIA_REFRESH_SECONDS='0')

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        cls.make_fixture(directory)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0))
            cls.port=sock.getsockname()[1]
        proc=subprocess.Popen([str(EXE),str(directory/'site.db'),'127.0.0.1',str(cls.port)],
                              env=cls.environment(directory))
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


class Api(Server):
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

    def test_resource_exports(self):
        for filters in [dict(package=0), dict(q='not-present'), dict(q='foo%_'),
                        *[dict(a=0, b=1, mode=m) for m in ('add', 'lost', 'same', 'del')]]:
            route = 'compare' if 'mode' in filters else 'search'
            rows = self.query(route, **filters)['results']
            expected = [dict(hash=r['hash'], type=r['type'], path=r['path'],
                             resourcePackageCount=len(r['resourcePackages'])) for r in rows]
            self.assertEqual(self.query('export', format='json', offset=1, limit=1, **filters),
                             expected)
            self.assertEqual(self.query('export', format='json', view='summary', **filters), expected)
            self.assertEqual(self.query('export', format='json', view='full', offset=1, limit=1,
                                        **filters), rows)
            code, text = self.get('/api/export?' + urlencode(dict(filters, format='csv')))
            self.assertEqual(code, 200)
            self.assertEqual([r['hash'] for r in csv.DictReader(io.StringIO(text))],
                             [r['hash'] for r in rows])
        for args in ('format=xml', 'view=full', 'format=csv&view=full', 'format=json&view=bad'):
            self.assertEqual(self.get('/api/export?' + args)[0], 400)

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


GUID = '00abcdef-1234-4321-abcd-123456789012'
OTHER = '00abcdef-1234-4321-abcd-123456789013'


def repository_fixture(tmp):
    fixture(tmp)

    def save(name, value):
        file = tmp / (name + '.json')
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(value))

    save('resource_packages', [[0, 5, 0], [1, 2, 1]])
    save('resources/REPO', {A: 0})
    save('resources/ORES', {B: 0})
    save('resources/GFXI', {C: 0})
    save('paths/ORES', [dict(hash=B, path='source.pc_ores')])
    save('paths/GFXI', [dict(hash=C, path='test.pc_gfx')])
    save('dynamic/builds', [dict(game='h2', releaseIds=[0], serverVersion='7.4.0',
                                 resourcePackages=[0])])
    save('dynamic/resource_packages', [['dynamic.rpkg', 2]])
    save('dynamic/resource_package_sets', [[0]])
    save('dynamic/resources/REPO', {A: 0})
    save('dynamic/resources/LOCR', {B: 0})
    save('repository/repositories', [dict(hash=A, sources=[[0, 0]]),
                                      dict(hash=A, sources=[], dynamicBuildIds=[0])])
    save('repository/ores', [dict(hash=B, sources=[[0, 0]])])
    save('repository/ores_sets', [[0]])
    save('repository/image_mappings', [['images/demo.jpg', C, 0]])
    save('repository/repository_sets', [[0], [1]])
    save('repository/entries/00', [
        [GUID, 0, dict(Name='Alpha', ItemType=1, Nested=[OTHER], Image='images/demo.jpg')],
        [GUID, 1, dict(Name='Bravo', ItemType=1, Nested=[OTHER])],
        [OTHER, 0, dict(Name='Agent', OutfitVariationIndex=2)],
    ])
    save('media', {'hitman3/demo.jpg': 'img/hitman3/demo.jpg'})
    build(tmp, tmp / 'site.db', tmp, tmp / 'media.json')


class MediaRefresh(Server):
    @staticmethod
    def make_fixture(directory):
        repository_fixture(directory)
        db = sqlite3.connect(directory / 'site.db')
        try:
            images = {'images/actors/new photo.jpg': None,
                      'images/unlockables/old.jpg': 'https://media.hitmaps.com/img/hitman3/unlockables/old.jpg'}
            db.execute("UPDATE revisions SET images=?,available=0 WHERE images!='{}'", (json.dumps(images),))
            db.commit()
        finally:
            db.close()

    @staticmethod
    def environment(directory):
        # Only the actors listing succeeds. No external network is needed.
        data = '[{"fullPath":"img/hitman3/actors/New Photo.jpg"}]'
        if os.name == 'nt':
            stub = directory / 'curl.cmd'
            stub.write_text('@echo off\necho ' + data + '\n')
        else:
            stub = directory / 'curl'
            stub.write_text("#!/bin/sh\necho '" + data + "'\n")
            stub.chmod(0o755)
        return dict(os.environ, PATH=str(directory), HASHSEARCH_MEDIA_REFRESH_SECONDS='60')

    def test_partial_refresh(self):
        for _ in range(100):
            health = json.loads(self.get('/health')[1])
            if health['mediaLastRefresh']:
                break
            time.sleep(.05)
        self.assertEqual(health['mediaDirectories'], 1)
        self.assertTrue(self.query('catalog')['repositoryMediaIndexed'])
        route = 'repository/entries'
        row, = self.query(route, snapshot=0, image='available')['results']
        self.assertEqual(row['images']['images/actors/new photo.jpg'],
                         'https://media.hitmaps.com/img/hitman3/actors/New%20Photo.jpg')
        self.assertTrue(row['images']['images/unlockables/old.jpg'].endswith('/old.jpg'))
        self.assertEqual(self.query(route + '/' + GUID, snapshot=0)['images'], row['images'])
        self.assertEqual(self.query(route, snapshot=0, image='unavailable')['total'], 0)


class RepositoryStatistics(Server):
    @staticmethod
    def make_fixture(directory):
        repository_fixture(directory)
        db = sqlite3.connect(directory / 'site.db')
        try:
            # Share one snapshot across games and duplicate its contents under a new ID.
            db.execute("INSERT INTO snapshots SELECT 2,0,build,package,game,source,archive "
                       "FROM snapshots WHERE id=1")
            db.execute("INSERT INTO snapshots SELECT 3,2,build,package,game,source,archive "
                       "FROM snapshots WHERE id=1")
            db.execute("INSERT INTO membership SELECT 2,guid,revision FROM membership WHERE content=0")
            db.commit()
        finally:
            db.close()

    def test_statistics_by_game(self):
        self.assertEqual(self.query('catalog')['repositoryStats'], {
            'h1': dict(uniqueIds=2, revisions=2, snapshots=1),
            'h2': dict(uniqueIds=2, revisions=3, snapshots=2),
        })


class RepositoryMappings(Server):
    @staticmethod
    def make_fixture(directory):
        repository_fixture(directory)
        db = sqlite3.connect(directory / 'site.db')
        try:
            db.execute("UPDATE revisions SET images=? WHERE images!='{}'",
                       (json.dumps({'images/demo.jpg': None, 'images/extra.jpg': None}),))
            db.execute("INSERT INTO snapshots SELECT 2,content,build,package,game,source,'chunk0patch5.rpkg' "
                       "FROM snapshots WHERE id=0")
            for patch in (1, 2, 3, 4, 10, 11):
                db.execute("INSERT INTO snapshots SELECT ?,content,build,package,game,source,? "
                           "FROM snapshots WHERE id=0", (patch + 10, f'chunk0patch{patch}.rpkg'))
            db.executemany("INSERT INTO mappings(build,path,hash,archive,gfxi) VALUES (?,?,?,?,?)", [
                (0, 'images/demo.jpg', A, 'chunk0patch5.rpkg', 'patch.pc_gfx'),
                (0, 'images/demo.jpg', B, 'chunk0patch2.rpkg', 'second.pc_gfx'),
                (0, 'images/demo.jpg', A, 'chunk0patch3.rpkg', 'third.pc_gfx'),
                (0, 'images/demo.jpg', B, 'chunk0patch10.rpkg', 'tenth.pc_gfx'),
                (0, 'images/extra.jpg', A, 'chunk0patch10.rpkg', 'future.pc_gfx'),
                (0, 'images/extra.jpg', C, 'first.rpkg', 'distinct.pc_gfx'),
                (0, 'images/demo.jpg', C, 'other.rpkg', 'test.pc_gfx'),
                (0, 'images/extra.jpg', B, 'first.rpkg', 'extra.pc_gfx'),
                (0, 'images/extra.jpg', B, 'second.rpkg', 'extra.pc_gfx'),
                (0, 'images/extra.jpg', C, 'second.rpkg', 'different.pc_gfx'),
                (1, 'images/extra.jpg', A, 'chunk0.rpkg', 'wrong-build.pc_gfx'),
            ])
            db.commit()
        finally:
            db.close()

    def test_patch_order(self):
        route = 'repository/entries/' + GUID
        for snap, expected in [(11, 'chunk0.rpkg'), (12, 'chunk0patch2.rpkg'),
                               (13, 'chunk0patch3.rpkg'), (14, 'chunk0patch3.rpkg'),
                               (20, 'chunk0patch10.rpkg'), (21, 'chunk0patch10.rpkg')]:
            mappings = self.query(route, snapshot=snap)['mappings']
            demo = [m['archive'] for m in mappings if m['image'] == 'images/demo.jpg']
            self.assertEqual(demo, [expected])
            if snap == 11:
                self.assertEqual(mappings[0]['oresHash'], B)
                self.assertEqual(mappings[0]['oresPath'], 'source.pc_ores')
            extra = {m['archive'] for m in mappings if m['image'] == 'images/extra.jpg'}
            self.assertEqual(extra, {'first.rpkg' if snap < 20 else 'chunk0patch10.rpkg'})
        for snap, count in [(11, 0), (12, 0), (14, 1)]:
            args = dict(snapshot=snap, field='gfxi', q=A)
            self.assertEqual(self.query('repository/entries', **args)['total'], count)
            self.assertEqual(len(self.query('repository/export', format='json', **args)), count)

    def test_mapping_priority(self):
        route = 'repository/entries/' + GUID
        pair = self.query(route + '/compare', before=0, after=2)
        for side, snapshot, key, archive in [('before', 0, C, 'chunk0.rpkg'),
                                              ('after', 2, A, 'chunk0patch5.rpkg')]:
            maps = self.query(route, snapshot=snapshot)['mappings']
            self.assertEqual(pair[side]['mappings'], maps)
            self.assertNotIn('oresHash', maps[-1])
            self.assertNotIn('oresPath', maps[-1])
            self.assertEqual([(m['image'], m['hash'], m['archive']) for m in maps], [
                ('images/demo.jpg', key, archive),
                ('images/extra.jpg', B, 'first.rpkg'),
                ('images/extra.jpg', C, 'first.rpkg'),
            ])
        for snap, key, total in [(0, A, 0), (2, A, 1), (0, B, 1)]:
            args = dict(snapshot=snap, field='gfxi', q=key)
            self.assertEqual(self.query('repository/entries', **args)['total'], total)
            self.assertEqual(len(self.query('repository/export', format='json', **args)), total)


class Repository(Server):
    make_fixture = staticmethod(repository_fixture)

    def test_repository_exports(self):
        for filters in [dict(snapshot=0), dict(snapshot=1), dict(snapshot=0, image='available'),
                        dict(snapshot=0, image='none'), dict(snapshot=0, field='gfxi', q=C),
                        dict(snapshot=0, category='NPC'), dict(snapshot=0, q='no-match')]:
            rows = self.query('repository/entries', **filters)['results']
            self.assertEqual(self.query('repository/export', format='json', offset=1, limit=1,
                                        **filters), rows)
            full = self.query('repository/export', format='json', view='full',
                              offset=1, limit=1, **filters)
            expected = [self.query('repository/entries/' + row['id'],
                                   snapshot=filters['snapshot'])['entry'] for row in rows]
            self.assertEqual(full, expected)
            code, text = self.get('/api/repository/export?' + urlencode(filters))
            self.assertEqual(code, 200)
            self.assertEqual(list(csv.reader(io.StringIO(text))),
                             [['GUID', 'Name', 'Category']] +
                             [[r['id'], r['name'], r['category']] for r in rows])
        for args in ('', 'snapshot=99', 'snapshot=0&format=xml', 'snapshot=0&image=bad',
                     'snapshot=0&view=full', 'snapshot=0&view=full&format=csv',
                     'snapshot=0&view=invalid&format=json'):
            self.assertEqual(self.get('/api/repository/export?' + args)[0], 400)

    def test_dynamic_resource_export(self):
        rows = self.query(kind='dynamic')['results']
        self.assertTrue(rows)
        self.assertEqual(self.query('export', format='json', view='full', kind='dynamic'), rows)

    def test_dynamic_archives(self):
        self.assertEqual(self.query('catalog')['dynamicCount'], 2)
        self.assertEqual(self.query(kind='dynamic', serverVersion='7.4.0')['total'], 2)
        self.assertEqual(self.query(version='2.0.0', store='dynamic')['total'], 2)
        self.assertEqual(self.query(dynamic='yes', type='TEMP')['total'], 0)
        self.assertEqual(self.query('resources/REPO/' + A)['resourcePackages'], [0, 2])
        self.assertEqual(self.query('compare', a=0, b=2, mode='same')['total'], 1)
        self.assertEqual(self.query('repository/snapshots', source='dynamic')[0]['build'], 2)

    def test_search_and_detail(self):
        route = 'repository/entries'
        self.assertEqual(self.query('repository/categories', snapshot=0), {'NPC': 1, 'Item': 1})
        self.assertEqual(self.query(route, snapshot=0, category='NPC')['total'], 1)
        self.assertEqual(self.query(route, snapshot=0, field='json', q='nested')['total'], 1)
        self.assertEqual(self.query(route, snapshot=0, image='available')['total'], 1)
        self.assertEqual(self.query(route, snapshot=0, field='gfxi', q=C)['total'], 1)
        self.assertEqual(self.query(route, snapshot=1, field='gfxi', q=C)['total'], 0)
        detail = self.query(route + '/' + GUID.upper(), snapshot=0)
        self.assertEqual(detail['mappings'][0]['path'], 'test.pc_gfx')
        self.assertEqual(detail['mappings'][0]['oresHash'], B)
        self.assertEqual(detail['mappings'][0]['oresPath'], 'source.pc_ores')
        self.assertEqual(detail['mappings'][0]['hash'], C)
        self.assertEqual(detail['entry']['ID_'], GUID)
        self.assertEqual(self.get('/api/' + route + '?snapshot=99')[0], 400)
        self.assertEqual(self.get('/api/' + route + '/' + OTHER + '?snapshot=1')[0], 404)

    def test_references_history_comparison(self):
        route = 'repository/entries/'
        refs = route + GUID + '/references'
        self.assertEqual(self.query(refs, snapshot=0)['outgoing'][0]['id'], OTHER)
        self.assertEqual(self.query(refs, snapshot=1)['outgoing'], [])
        incoming = self.query(route + OTHER + '/references', snapshot=0)['incoming']
        self.assertEqual(incoming[0]['id'], GUID)
        self.assertEqual(len(self.query(route + GUID + '/history')), 2)
        diff = self.query(route + GUID + '/compare', before=0, after=1)
        self.assertEqual(diff['after']['entry']['Name'], 'Bravo')
        self.assertTrue(diff['changes'])
        removed = self.query(route + OTHER + '/compare', before=0, after=1)
        self.assertIsNone(removed['after'])



if __name__=='__main__':
    unittest.main(argv=sys.argv[:1],verbosity=2)
