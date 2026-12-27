"""공용 9-space 팩 빌더. 각 build_*.py 에서 ``Pack(slug, title)`` 로 쓴다.

uid 는 팩 슬러그를 네임스페이스로 써서 팩 간 노드 id 충돌을 막는다.

출력 형식의 정본은 :mod:`opencrab.pack.schema`(레코드 모양)와
:mod:`opencrab.pack.jsonl_io`(물리 레이아웃)다. 이 모듈은 그 계약대로 쓰는 쪽이며
집합·표를 재선언하지 않는다 — 재선언이 두 번의 실사고를 만든 원인이다.
"""

import copy
import json
import os
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from opencrab.common import provenance as _provenance
from opencrab.pack.jsonl_io import write_jsonl_sharded
from opencrab.pack.normalize import fill_kind, resolve_edge, resolve_node_space_type
from opencrab.pack.schema import (
    ALL_SPACES,
    ALLOWED,
    KEEP,
    NODE_STRUCT_KEYS,
    NODE_TYPE_OVERRIDE,
    RESERVED_NODE_KEYS,
    TRACE_SRC,
    PackSchemaError,
    validate_node_props,
)

# 아래 언더스코어 별칭은 이관 전 이름이다. 본문을 손대지 않고 계약을 schema 로
# 옮기기 위해 유지한다 — 이름 일괄 치환을 섞으면 "그대로 옮겼다"는 diff 검증이 무의미해진다.
_ALLOWED = ALLOWED
_KEEP = KEEP
_TRACE_SRC = TRACE_SRC
_NTO = NODE_TYPE_OVERRIDE
_NODE_STRUCT_KEYS = NODE_STRUCT_KEYS
_RESERVED_NODE_KEYS = RESERVED_NODE_KEYS

_NS = uuid.UUID('6ba7b810-9dad-11d1-80b4-00c04fd430c8')

# 이 모듈 안에서는 안 쓰지만 **모듈 속성으로 노출돼야 하는** 이름들.
# 기존 빌더들이 `<이 모듈>.json.dumps(...)`, `<이 모듈>.ALL_SPACES`,
# `<이 모듈>._NODE_STRUCT_KEYS` 처럼 모듈을 통해 접근한다(실측: json 3곳,
# ALL_SPACES 2곳, _NODE_STRUCT_KEYS 1곳). __all__ 에 올려 린터가 미사용으로
# 지우지 못하게 하고, 지우면 무엇이 깨지는지 여기 남긴다.
__all__ = [
    'Pack', 'ALL_SPACES', 'DEFAULT_OUT_ROOT',
    'json', '_NODE_STRUCT_KEYS', '_RESERVED_NODE_KEYS',
]

# 호스트 리포가 주입하는 출력 루트 기본값. 호스트 쪽 shim 이 자기 __file__
# 기준으로 이 값을 세팅한다.
#
# **환경변수를 쓰지 않는 이유가 중요하다.** 한때 shim 이
# `os.environ.setdefault('PACK_OUT_ROOT', ...)` 로 기본값을 넣었는데, 그러면
# `os.environ.get('PACK_OUT_ROOT')` 로 "호출자가 드라이런을 지정했는가"를 판정하던
# 코드가 **항상 참**이 된다. 실제로 그 때문에 운영 빌드가 git 추적 산출물
# (git 추적 산출물) 대신 스크래치 경로로 조용히 새 나갔다
# (2026-08-04 검증에서 발각). 프로세스 전역 상태를 건드리지 않고 모듈 변수로 받는다.
DEFAULT_OUT_ROOT: str | None = None


def _means_evidence(label, space):
    """이 공간에서 적은 라벨이 근거를 가리킨다는 뜻인가."""
    label = str(label)
    return label.upper() in ('SUPPORTED_BY', 'HAS_EVIDENCE') or resolve_edge(label, space, 'evidence')[1] in (
        'evidenced_by', 'supports', 'cites')


def _contradiction(label, space):
    return space in ('claim', 'policy') and (label or '').upper() == 'CONTRADICTS'


class Pack:
    def __init__(self, slug, title, source_type='reference-public', out_root=None):
        # 출력 루트 결정 순서: 인자 > PACK_OUT_ROOT env > 호스트 주입 기본값.
        #
        # 이전에는 `Path(__file__).parents[2] / <출력 디렉터리>` 로 자동 유도했다.
        # 그 코드가 호스트 리포 안에 있는 동안에는 맞았지만, 이 모듈이 이리로 옮겨온
        # 지금은 **이 리포 안에** 출력 디렉터리를 만들고 mkdir(exist_ok=True) 라
        # **예외 없이 조용히 성공**한다. 팩이 엉뚱한 곳에 쌓이는데 아무도 모른다.
        if out_root is None:
            out_root = os.environ.get('PACK_OUT_ROOT') or DEFAULT_OUT_ROOT
        if not out_root:
            raise ValueError(
                'Pack(out_root=...) 또는 PACK_OUT_ROOT env 로 출력 루트를 지정하라. '
                '자동 유도는 리포를 넘는 순간 조용히 틀린 곳에 쓴다.')
        self.slug = slug
        self.title = title
        self.source_type = source_type
        self.out = Path(out_root) / slug
        self.out.mkdir(parents=True, exist_ok=True)
        self.now = datetime.now(UTC).isoformat()
        self.nodes, self.edges, self.chunks = [], [], []
        self._nid, self._ek = set(), set()
        self._evidx = {}
        self._space = {}                 # id → space (grammar 정합화용)
        self._ev_of = {}                 # resource id → [evidence id] (traceability 리타겟용)
        self._calls = []                 # edge() 호출과 그 호출이 만든 엣지
        self._aimed = set()              # 첫 근거를 기다리는 자료 id와 아직 등록하지 않은 반박 근거 id
        self._late = False               # 기다리던 근거가 생겨 엣지를 다시 놓아야 하는가
        self._eskip = Counter()          # 정합 불가로 드롭된 엣지 (raw_label, ss, ts). 호출자가 적은 쌍이다

    def uid(self, *p):
        return str(uuid.uuid5(_NS, ':'.join([self.slug] + [str(x) for x in p])))

    def node(self, nid, label, node_type, space, props=None):
        """노드 1건 기록. props는 **평면 dict**로 넘긴다 (예: {'mst': '268103'}).

        props는 노드의 중첩 "properties" 키에 담긴다. 최상위로 펼치지 않는다.
        이것이 저장소 정본 형태다 — 적재기의 노드 변환(`normalize.transform_node`),
        MCP pack_ingest, cloud-pack 조립기, 팩 분할기가 모두 중첩 "properties"만 읽는다.
        2026-08-03 이전 생산자는 최상위로 펼쳤고, 그 결과 그 생산자로 만든 팩의
        노드 커스텀 필드가 라이브 그래프에 하나도 실리지 않았다(실측 확인).
        """
        if nid in self._nid:
            return nid
        p = dict(props) if props else {}
        # 규약 검사는 schema 가 정본이다(예전에는 여기 인라인이라 소비자 쪽 검사와
        # 어긋날 수 있었다). PackSchemaError 는 ValueError 하위라 기존 except 절이 그대로 잡는다.
        validate_node_props(nid, p)
        self._nid.add(nid)
        self._space[nid] = space
        if space == 'evidence' and nid in self._aimed:
            self._aimed.remove(nid)
            self._late = True
        # source_type은 파일의 최상위 구조 필드다. 적재기는 최상위의 값을 저장하지 않으므로 저장소에서는 이 값으로
        # 가를 수 없다(#1167). 저장된 값을 읽는 코드도 없다. 중첩에 남기면 이 값이 있는 노드에만 속성이 생긴다.
        rec = {'id': nid, 'workspace_id': self.slug, 'label': label[:300],
               'node_type': node_type, 'space': space,
               'source_type': p.pop('source_type', self.source_type),
               'created_at': self.now}
        if p:
            rec['properties'] = p
        self.nodes.append(rec)
        return nid

    def edge(self, src, tgt, label, props=None):
        """Write a grammar-valid edge or record a grammar skip.

        A traceability edge to a resource goes to the first evidence of that
        resource when the grammar accepts that pair, and to the resource when
        it does not (#1167). When the resource gets its first evidence after
        this call, ``validate`` and ``save`` place the edges again in the order
        of the calls. The order of ``edge`` and ``ev`` does not change the file.
        KEEP pairs and valid resolve_edge mappings stay as they are.
        For a claim or policy, ``contradicts`` goes from the evidence to the claim or policy.
        Invalid mappings write no edge and increment _eskip with the pair of
        the caller. Unknown endpoint spaces pass through.
        """
        ss, tt = self._space.get(src), self._space.get(tgt)
        call = (src, tgt, label, dict(props or {}), ss, tt)
        made = self._place(*call)
        if made:
            self.edges.append(made)
        self._calls.append([call, made])
        if ss in _TRACE_SRC and tt == 'resource' and not self._ev_of.get(tgt):
            self._aimed.add(tgt)
        if tt is None and _contradiction(label, ss):
            self._aimed.add(tgt)

    @staticmethod
    def _fit(src, tgt, label, ss, tt):
        """The edge ``(source, relation, target)`` that the grammar accepts for this pair, or None."""
        if not (ss and tt):
            return src, label, tgt
        if tt == 'evidence' and _contradiction(label, ss) and 'contradicts' in _ALLOWED.get((tt, ss), ()):
            return tgt, 'contradicts', src
        if (ss, tt) in _KEEP:
            return src, _KEEP[(ss, tt)], tgt
        m_ss, rel, m_tt, reverse = resolve_edge(label, ss, tt)
        trace_guard = ss in _TRACE_SRC and tt in ('evidence', 'resource')
        if rel not in _ALLOWED.get((m_ss, m_tt), ()) or (reverse and trace_guard):
            return None
        return (tgt, rel, src) if reverse else (src, rel, tgt)

    def _place(self, src, tgt, label, props, ss, tt):
        """Return the new edge record of one ``edge`` call. None: a repeated edge or a grammar skip."""
        if tt is None and self._space.get(tgt) == 'evidence' and _contradiction(label, ss):
            tt = 'evidence'
        targets = [(tgt, tt)]
        if ss in _TRACE_SRC and tt == 'resource':
            targets = [*((e, 'evidence') for e in self._ev_of.get(tgt, ())[:1]), (tgt, tt)]
        fit = next(((space, found) for end, space in targets if (found := self._fit(src, end, label, ss, space))), None)
        if fit is None:
            self._eskip[(label, ss, tt)] += 1
            return None
        space, (out_src, rel, out_tgt) = fit
        k = f'{out_src}|{rel}|{out_tgt}'
        if k in self._ek:
            return None
        self._ek.add(k)
        p = dict(props)
        fill_kind(p, label, ss, space)   # 라벨이 cites로 바뀌면 적재기는 원래 라벨을 모른다(#1114)
        if rel != label:
            p['source_label'] = label
        return {'id': self.uid('edge', out_src, rel, out_tgt), 'workspace_id': self.slug,
                'source_id': out_src, 'target_id': out_tgt, 'label': rel,
                'created_at': self.now, 'properties': p}

    def _settle(self):
        """자료의 첫 근거나 반박의 끝점이 뒤에 생기면 모든 엣지를 호출 순서대로 다시 놓는다.

        같은 자리에 남는 엣지는 있던 객체를 그대로 쓴다. 호출자가 ``edges``에 직접 넣은 것은 뒤에 남고 뺀 것은
        되살리지 않는다."""
        if not self._late:
            return
        self._late = False
        held, own, edges = {id(e) for e in self.edges}, set(), []
        self._ek.clear()
        self._eskip.clear()
        for entry in self._calls:
            call, before = entry
            if before:
                own.add(id(before))
                if id(before) not in held:
                    continue
            made = self._place(*call)
            if made and before and made['id'] == before['id']:
                made = before
            entry[1] = made
            if made:
                edges.append(made)
        self.edges[:] = edges + [e for e in self.edges if id(e) not in own]

    def ev(self, eid, doc_id, label, text, extra=None, ntype='TextEvidence', node_props=None, *, provenance=None):
        """evidence 노드 + 청크 + contains 엣지를 함께 생성한다.
        extra: 청크(chunks.jsonl) metadata에만 병합되는 부가정보(예: evidence_index 옆 필드).
        node_props: evidence 노드(nodes.jsonl) properties에만 펼쳐지는 부가정보(예: mst, article).
        두 값은 서로 독립이며 자동으로 복사되지 않는다 — 노드와 청크 양쪽에 싣고 싶으면 호출자가
        같은 dict(또는 각각 dict)를 extra와 node_props 양쪽에 명시적으로 넘겨야 한다.
        node_props 생략 시(기본값 None) 노드 생성 동작은 이전과 동일하다.
        provenance: 이 글이 어느 원본의 어디에서 왔는지(#1092). 청크와 노드 양쪽에 같은 값을 적는다.
        모양은 docs/pack-contract-layer.md의 "출처 필드" 절에 있다. 모양이 틀리면 PackSchemaError다.
        원본에서의 글자 자리는 provenance의 location에 적는다. 청크 자신의 길이는 적지 않는다.
        주의: eid가 이미 등록돼 있으면 아무것도 만들지 않고 그 id만 반환한다.
        이때 extra와 node_props는 조용히 무시되며 반환값으로는 구분할 수 없다.
        같은 eid에 뒤늦게 속성을 덧붙이려는 용도로 재호출하지 마라."""
        if eid in self._nid:
            return eid
        origin = {}
        if provenance is not None:
            wrong = _provenance.problems(provenance)
            if wrong:
                raise PackSchemaError(f"ev({eid!r}) provenance: {'; '.join(wrong)}")
            origin = {_provenance.KEY: copy.deepcopy(provenance)}   # 호출자가 같은 객체를 고쳐 다시 넘긴다.
        self._evidx[doc_id] = self._evidx.get(doc_id, 0) + 1
        self.node(eid, label, ntype, 'evidence', {**(node_props or {}), **origin})
        self._ev_of.setdefault(doc_id, []).append(eid)
        if doc_id in self._aimed:
            self._aimed.discard(doc_id)
            self._late = True
        self.edge(doc_id, eid, 'contains')
        meta = {'evidence_index': self._evidx[doc_id], 'source_package_title': self.title,
                **(extra or {}), **origin}
        self.chunks.append({'id': eid, 'document_id': doc_id, 'workspace_id': self.slug,
                            'text': text.strip(), 'source': doc_id, 'source_type': self.source_type,
                            'created_at': self.now, 'metadata': meta})
        return eid

    def resource(self, slug, label, nt='Document', props=None):
        rid = self.uid('resource', slug)
        self.node(rid, label, nt, 'resource', props)
        return rid

    def subject(self, slug, label, nt='Org', props=None):
        sid = self.uid('subject', slug)
        self.node(sid, label, nt, 'subject', props)
        return sid

    def concept(self, slug, label, desc=''):
        nid = self.uid('concept', slug)
        self.node(nid, label, 'Concept', 'concept', {'description': desc} if desc else None)
        return nid

    def claim(self, slug, label, desc=''):
        nid = self.uid('claim', slug)
        self.node(nid, label, 'Claim', 'claim', {'description': desc} if desc else None)
        return nid

    def community(self, slug, label, desc=''):
        nid = self.uid('community', slug)
        self.node(nid, label, 'Community', 'community', {'description': desc} if desc else None)
        return nid

    def outcome(self, slug, label, desc=''):
        nid = self.uid('outcome', slug)
        self.node(nid, label, 'Outcome', 'outcome', {'description': desc} if desc else None)
        return nid

    def lever(self, slug, label, desc=''):
        nid = self.uid('lever', slug)
        self.node(nid, label, 'Lever', 'lever', {'description': desc} if desc else None)
        return nid

    def policy(self, slug, label, desc=''):
        nid = self.uid('policy', slug)
        self.node(nid, label, 'Policy', 'policy', {'description': desc} if desc else None)
        return nid


    def validate(self, strict=None):
        """먼저 _settle로 뒤늦게 생긴 근거에 맞춰 엣지를 다시 놓는다. 그 뒤에는 팩을 바꾸지 않는다.

        (e) 노드 최상위의 비구조 키가 있으면 항상 ValueError를 낸다.
        strict=True이면 (a) 문법 위반, (c) 끊어진 참조, (f) node_type 때문에 적재할 때
        공간이 바뀌는 노드도 ValueError로 거부한다. strict=False이면 이 셋은 경고만 한다.
        strict가 None이면 PACK_LIB_STRICT=1일 때만 엄격하게 검사한다.
        (b) 근거 연결이 없는 claim과 concept, (d) 빈 공간, (g) 뜻이 바뀐 라벨은
        경고만 한다. 문법에 맞춰 정규화한 엣지 수는 알림으로 출력한다.
        """
        self._settle()
        if strict is None:
            strict = os.environ.get('PACK_LIB_STRICT') == '1'
        errors = []

        # (e) 노드 properties 형태 — 커스텀 필드가 최상위에 펼쳐져 있으면 로더가 통째로 버린다.
        # 이 검사가 없어서 그 생산자로 만든 팩 전량의 노드 커스텀 필드가 라이브에서 죽어 있었고
        # 어떤 게이트에서도 안 걸렸다(2026-08-03 발각). 생산자 이탈을 여기서 막는다.
        stray = Counter()
        for n in self.nodes:
            for k in n:
                if k not in _NODE_STRUCT_KEYS:
                    stray[k] += 1
        if stray:
            msg = (f'노드 최상위에 비구조 키 {len(stray)}종 {sum(stray.values())}건: '
                   f'{sorted(stray)[:8]}. 커스텀 필드는 중첩 "properties"에 넣어야 로더가 읽는다')
            print(f'  ⚠ {msg}')
            errors.append(msg)          # strict 여부와 무관하게 차단 — 조용한 데이터 유실이다

        # (c) dangling node refs — 엣지가 참조하는 노드가 실제 등록 안 됨
        dangling = [e for e in self.edges if e['source_id'] not in self._nid or e['target_id'] not in self._nid]
        if dangling:
            msg = f'dangling 노드 참조 엣지 {len(dangling)}건 (edge() 호출이 node() 등록 전에 일어났을 가능성)'
            print(f'  ⚠ {msg}')
            if strict:
                errors.append(msg)

        # (a) grammar 위반 + normalization 집계 (space 미확정 엣지는 검증을 우회한다)
        viol, fixed = Counter(), Counter()
        for e in self.edges:
            ss, tt = self._space.get(e['source_id']), self._space.get(e['target_id'])
            if ss is None or tt is None:
                continue
            label = e['label']
            ok = label in _ALLOWED.get((ss, tt), ()) or _KEEP.get((ss, tt)) == label
            if not ok:
                viol[(ss, tt, label)] += 1
            src_label = (e.get('properties') or {}).get('source_label')
            if src_label and src_label != label:
                fixed[(ss, tt, src_label, label)] += 1
        if viol:
            n = sum(viol.values())
            msg = f'grammar 위반 엣지 {n}건 (space쌍 검증 우회 — 호출 순서 확인 필요)'
            print(f'  ⚠ {msg}:')
            for (ss, tt, lab), c in viol.most_common(8):
                print(f'      {c:4}  {ss}→{tt}  {lab}')
            if strict:
                errors.append(msg)
        # (g) 뜻이 바뀐 라벨(#1167). 결과는 그대로 두고 센다.
        changed = Counter()
        for (ss, tt, raw, rel), n in fixed.items():
            evidence_label = _means_evidence(raw, ss)
            if (_KEEP.get((ss, tt)) == rel and not evidence_label) or (
                    ss in _TRACE_SRC and tt == 'resource' and evidence_label):
                changed[(ss, tt, raw, rel)] = n
        if changed:
            print(f'  ⚠ 뜻이 바뀐 라벨 {sum(changed.values())}건 (다른 라벨을 쓰거나 근거를 더하라):')
            for (ss, tt, raw, rel), c in changed.most_common(8):
                print(f'      {c:4}  {ss}→{tt}  {raw} → {rel}')
            if len(changed) > 8:
                print(f'      그 밖의 라벨 {len(changed) - 8}종')
        if fixed:
            n = sum(fixed.values())
            print(f'  ℹ grammar 정규화 엣지 {n}건 (원본 라벨 -> 정합 라벨):')
            for (ss, tt, raw, rel), c in fixed.most_common(8):
                print(f'      {c:4}  {ss}→{tt}  {raw} → {rel}')

        # (b) claim/concept 중 evidence 연결(evidence_refs) 없는 노드 — 경고만
        ev_touch = set()
        for e in self.edges:
            ss, tt = self._space.get(e['source_id']), self._space.get(e['target_id'])
            if ss == 'evidence':
                ev_touch.add(e['target_id'])
            if tt == 'evidence':
                ev_touch.add(e['source_id'])
        need = [n for n in self.nodes if n['space'] in ('claim', 'concept')]
        unlinked = [n for n in need if n['id'] not in ev_touch]
        if unlinked:
            print(f'  ⚠ evidence_refs 없는 claim/concept {len(unlinked)}/{len(need)}건')

        # (d) 9-space 커버리지 리포트 — 경고만
        space_cnt = Counter(n['space'] for n in self.nodes)
        empty = [sp for sp in ALL_SPACES if space_cnt.get(sp, 0) == 0]
        if empty:
            print(f'  ⚠ 9-space 비어있음: {empty}')

        # (f) 로더가 node_type에 따라 선언한 공간을 바꾸는지 검사한다.
        #     적재 시 로더가 노드 space를 바꿔 연결 엣지가 대량 skip된다(예: evidence 노드에
        #     node_type='Law' → 로더가 resource로 remap → 엣지 grammar 위반 skip).
        #
        #     이관 전에는 이 표가 적재기에만 있어 `try: from <적재기> import
        #     NODE_TYPE_OVERRIDE / except: _NTO = None` 으로 가져왔다. 즉 import 가
        #     실패하면 이 검사가 **통째로 조용히 꺼진다**.
        #
        #     실측 정정(2026-08-04 적대 검증): opencrab 이 설치된 인터프리터에서는 그 지연
        #     import 가 성공해 검사가 켜져 있었다(개발·운영 양쪽 확인). 꺼지는 조건은
        #     "opencrab 미설치"뿐이다. 이전 주석이 "대부분의 빌드 환경에서 꺼져 있었다"고
        #     쓴 것은 근거 없는 과장이었다. **이관의 실제 이득은 "꺼져 있던 걸 켰다"가
        #     아니라 "import 실패로 꺼질 수 있는 경로를 없애고 역의존을 제거했다"다.**
        hazard = Counter()
        for n in self.nodes:
            nt = n.get('node_type')
            if nt in _NTO and (moved := resolve_node_space_type(n['space'], nt)[0]) != n['space']:
                hazard[(n['space'], nt, moved)] += 1
        if hazard:
            total = sum(hazard.values())
            msg = (f'로더 node_type remap 함정 {total}건 — 선언 space와 로더 remap 후 space가 달라 '
                   f'적재 시 연결 엣지가 skip됨')
            print(f'  ⚠ {msg}:')
            for (sp, nt, rsp), c in hazard.most_common(8):
                print(f'      {c:4}  node_type={nt!r}: 선언 {sp} → 로더 {rsp}  (권장: {sp}에 맞는 타입, 예 evidence→TextEvidence)')
            if strict:
                errors.append(msg)

        if errors:
            # (e) 노드 properties 형태는 strict와 무관하게 항상 차단하므로 문구를 뭉뚱그리지 않는다.
            # 예전 문구가 'PACK_LIB_STRICT'만 언급해 env를 끄면 우회된다고 오해할 여지가 있었다.
            hint = ('PACK_LIB_STRICT=1 항목 또는 항상 차단 항목' if strict
                    else '항상 차단 항목(strict 무관)')
            raise ValueError(f'pack validate 실패 [{hint}]: ' + '; '.join(errors))

    def save(self):
        self.validate()
        # shard-aware rewrite: 총량이 SHARD_LIMIT(기본 40MB) 이하면 단일 파일 그대로,
        # 초과면 nodes.00.jsonl … 로 분할(base 제거) — GitHub 50MB 경고/100MB 리밋 대응.
        write_jsonl_sharded(self.out/'nodes.jsonl', self.nodes)
        write_jsonl_sharded(self.out/'edges.jsonl', self.edges)
        write_jsonl_sharded(self.out/'chunks.jsonl', self.chunks)
        print(f'FINAL {self.slug}: {len(self.nodes)} nodes, {len(self.edges)} edges, {len(self.chunks)} chunks')
        print('  spaces:', dict(Counter(n['space'] for n in self.nodes)))
        if self._eskip:
            drop = sum(self._eskip.values())
            print(f'  ⚠ grammar 드롭 엣지 {drop}건 (정합 불가 라벨 또는 공간쌍):')
            for (lab, ss, ts), n in self._eskip.most_common(8):
                print(f'      {n:4}  {lab}  {ss}→{ts}')
