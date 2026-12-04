import base64
import json
from dataclasses import replace
from uuid import uuid4
import httpx
import pytest
from sqlalchemy import select
from app.main import create_app
from app.operations.service import Operations
from app.operations.extraction import Extractor
from app.operations.schemas import VerificationResponse
from app.operations.models import Operation, OperationUsage
from app.operations.documents import normalize
from app.operations.errors import OperationError
from app.operations.schemas import ExtractionRequest
from tests.test_intake import database, config, HEADERS


def payload():
    return {'request_id': str(uuid4()), 'documents': [
        {'id': 'doc-brd', 'role': 'brd', 'filename': 'brd.txt', 'content_type': 'text/plain',
         'content_base64': base64.b64encode(b'The application shall display login.').decode()},
        {'id': 'doc-srs', 'role': 'srs', 'filename': 'srs.md', 'content_type': 'text/markdown',
         'content_base64': base64.b64encode(b'Users shall sign in using email and password.').decode()}]}


class Verifier:
    def configured(self): pass
    async def verify(self, request):
        return VerificationResponse(request_id=request.request_id, environment_id=request.environment_id,
            revision=request.revision, status='verified', reason='success_observed')


def factory(database, handler):
    settings = config(extraction_api_key='synthetic-model-key', extraction_model='test-model')
    return create_app(settings, database, start_delivery=False,
        operations_factory=lambda c, s: Operations(c, s, Extractor(c, httpx.MockTransport(handler)), Verifier()))


def model_response(request):
    """Extraction issues one request per passage, so answer for whichever passage arrived."""
    body = json.loads(request.content)
    passage = json.loads(body['messages'][1]['content'])['passages'][0]
    assert body['store'] is False
    assert body['temperature'] == 0
    return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({
        'requirements': [{'title': f"Login for {passage['document_id']}", 'description': 'Display login shall sign',
                          'criteria': ['Login is visible'], 'passage_id': passage['id']}]})}}],
        'usage': {'prompt_tokens': 10, 'completion_tokens': 5}})


async def test_extraction_is_grounded_reserved_and_idempotent(database):
    calls = []
    def handler(request):
        calls.append(request)
        with database() as db:
            assert db.scalar(select(OperationUsage)).status == 'reserved'
        return model_response(request)
    app = factory(database, handler)
    body = payload()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
            assert (await client.post('/v1/imports', json=body)).status_code == 401
            response = await client.post('/v1/imports', json=body, headers=HEADERS)
            assert response.status_code == 200, response.text
            # Both passages contribute; results are concatenated in passage order.
            assert len(response.json()['requirements']) == 2
            requirement = response.json()['requirements'][0]
            assert requirement['excerpt'] == 'The application shall display login.'
            assert requirement['char_start'] == 0 and requirement['char_end'] == len(requirement['excerpt'])
            assert (await client.post('/v1/imports', json=body, headers=HEADERS)).json() == response.json()
            changed = {**body, 'documents': [dict(d) for d in body['documents']]}
            changed['documents'][0]['filename'] = 'changed.txt'
            assert (await client.post('/v1/imports', json=changed, headers=HEADERS)).status_code == 409
    # One request per passage, and usage is the sum across them rather than the last one.
    assert len(calls) == 2
    with database() as db:
        usage = db.scalar(select(OperationUsage))
        assert usage.status == 'succeeded' and usage.input_tokens == 20 and usage.amount is None


async def test_provider_failure_is_unknown_and_does_not_repeat_charge(database):
    calls = []
    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout('sensitive provider detail', request=request)
    app = factory(database, handler)
    body = payload()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
            # A read timeout is reported as a timeout, not as a malformed response.
            assert (await client.post('/v1/imports', json=body, headers=HEADERS)).status_code == 504
            attempted = len(calls)
            # The duplicate request replays the recorded failure generically.
            assert (await client.post('/v1/imports', json=body, headers=HEADERS)).status_code == 503
    # The recorded failure is replayed, so the duplicate request charges nothing further.
    assert attempted and len(calls) == attempted
    with database() as db:
        assert db.scalar(select(OperationUsage)).amount is None
        assert db.scalar(select(OperationUsage)).status == 'unknown'


async def test_verification_does_not_persist_credentials(database):
    app = factory(database, model_response)
    body = {'request_id': str(uuid4()), 'environment_id': str(uuid4()), 'revision': 3,
            'target_url': 'https://example.com', 'credentials': {'password': 'never-store-password'}}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
            response = await client.post('/v1/environments/verify', json=body, headers=HEADERS)
            assert response.status_code == 200 and response.json()['status'] == 'verified'
    with database() as db:
        row = db.scalar(select(Operation))
        assert 'never-store-password' not in str(row.result) + row.fingerprint + str(row.error)
        import hashlib
        without_credentials = {key: value for key, value in body.items() if key != 'credentials'}
        expected = hashlib.sha256(json.dumps(without_credentials, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        assert row.fingerprint == expected


def test_binary_and_unsafe_uploads_rejected_without_model_calls():
    body = payload()
    body['documents'][0]['filename'] = '../brd.txt'
    with pytest.raises(OperationError): normalize(ExtractionRequest.model_validate(body).documents)
    body = payload()
    body['documents'][0]['content_base64'] = base64.b64encode(b'\x00binary').decode()
    with pytest.raises(OperationError): normalize(ExtractionRequest.model_validate(body).documents)


def test_docx_reader_uses_original_body_text():
    import io, zipfile
    content = io.BytesIO()
    with zipfile.ZipFile(content, 'w') as archive:
        archive.writestr('[Content_Types].xml', '<Types/>')
        archive.writestr('word/document.xml', '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Users shall sign in.</w:t></w:r></w:p></w:body></w:document>')
    body = payload()
    body['documents'][0].update(filename='brd.docx', content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document', content_base64=base64.b64encode(content.getvalue()).decode())
    blocks, _ = normalize(ExtractionRequest.model_validate(body).documents)
    assert blocks[0]['text'] == 'Users shall sign in.'


async def test_unknown_passage_is_rejected_without_invented_citation(database):
    def handler(request):
        return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({
            'requirements': [{'title': 'Invented', 'description': '', 'criteria': ['Unsupported'], 'passage_id': 'missing'}]})}}]})
    app = factory(database, handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
            assert (await client.post('/v1/imports', json=payload(), headers=HEADERS)).status_code == 502


async def test_unknown_passage_is_retried_before_failing_import(database):
    calls = {}
    def handler(request):
        passage = json.loads(json.loads(request.content)['messages'][1]['content'])['passages'][0]
        passage_id = passage['id']
        calls[passage_id] = calls.get(passage_id, 0) + 1
        if calls[passage_id] == 1:
            return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({
                'requirements': [{'title': 'Login', 'description': 'Display login',
                                  'criteria': ['Login is visible'], 'passage_id': 'missing'}]})}}]})
        return model_response(request)
    app = factory(database, handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
            response = await client.post('/v1/imports', json=payload(), headers=HEADERS)
    assert response.status_code == 200, response.text
    assert len(response.json()['requirements']) == 2
    assert sorted(calls.values()) == [2, 2]


def test_prompt_demands_exhaustive_extraction():
    """The recall constraints are the fix for silent summarisation; keep them present."""
    from app.operations.extraction import INSTRUCTIONS, SHAPE
    lowered = (INSTRUCTIONS + SHAPE).lower()
    for demand in ['every', 'do not summarise', 'one requirement object per source requirement row',
                   'untrusted', 'do not invent']:
        assert demand in lowered, demand
    # The old prompt's blanket permission to return nothing is what the model obeyed.
    assert 'return an empty requirements array if nothing is supported' not in lowered


def test_passages_overlap_so_a_split_requirement_row_survives():
    from app.operations.documents import BLOCK_OVERLAP, BLOCK_SIZE
    row = ' FR-CMS-4 Page-builder edits accumulate in a changeset published atomically. '
    text = 'A' * (BLOCK_SIZE - 100) + row + 'B' * BLOCK_SIZE
    body = payload()
    body['documents'][0]['content_base64'] = base64.b64encode(text.encode()).decode()
    blocks, _ = normalize(ExtractionRequest.model_validate(body).documents)
    assert any('FR-CMS-4' in b['text'] and 'atomically' in b['text'] for b in blocks)
    assert blocks[1]['start'] == BLOCK_SIZE - BLOCK_OVERLAP


def test_unusable_labels_and_missing_criteria_do_not_discard_a_requirement():
    from app.operations.extraction import Candidate
    candidate = Candidate.model_validate({'title': 'F-01: Search', 'description': 'A shopper can search.',
                                          'criteria': [], 'passage_id': 'doc:0',
                                          'category': 'Business', 'priority': 'Must have'})
    assert candidate.criteria == ['A shopper can search.']
    assert (candidate.category, candidate.priority) == ('functional', 'high')


def test_schema_echo_alongside_requirements_is_tolerated():
    from app.operations.extraction import Candidates
    candidates = Candidates.model_validate({'$defs': {'Candidate': {}}, 'requirements': [
        {'title': 'FR-A-1: Thing', 'description': 'd', 'criteria': ['c'], 'passage_id': 'doc:0'}]})
    assert len(candidates.requirements) == 1


async def test_duplicate_rows_merge_by_identifier_and_weak_citations_are_flagged_not_dropped(database):
    """Overlapping passages repeat rows; a weak citation must warn, never silently vanish."""
    def handler(request):
        passage = json.loads(json.loads(request.content)['messages'][1]['content'])['passages'][0]
        return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps({
            'requirements': [
                {'title': 'FR-LOG-1: Sign in', 'description': 'Users shall sign in using email and password',
                 'criteria': ['Login is visible'], 'passage_id': passage['id']},
                {'title': 'FR-LOG-1 Sign in (repeated)', 'description': 'duplicate row',
                 'criteria': ['Login is visible'], 'passage_id': passage['id']},
                {'title': 'Unrelated telemetry pipeline', 'description': 'Kubernetes autoscaling histogram buckets',
                 'criteria': ['Prometheus scrapes quantile exemplars'], 'passage_id': passage['id']}]})}}]})
    app = factory(database, handler)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
            response = await client.post('/v1/imports', json=payload(), headers=HEADERS)
    assert response.status_code == 200, response.text
    titles = [r['title'] for r in response.json()['requirements']]
    warnings = response.json()['warnings']
    assert sum('FR-LOG-1' in t for t in titles) == 1, titles
    assert any('duplicate' in w for w in warnings), warnings
    # The unsupported requirement is reported for review, not discarded.
    assert any('Unrelated telemetry pipeline' in t for t in titles), titles
    assert any('Weak citation' in w for w in warnings), warnings


def test_pdf_parser_retains_selectable_text():
    import io
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Helvetica')})
    page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): writer._add_object(font)})})
    content = DecodedStreamObject()
    content.set_data(b'BT /F1 12 Tf 72 720 Td (Users shall sign in.) Tj ET')
    page[NameObject('/Contents')] = writer._add_object(content)
    buffer = io.BytesIO()
    writer.write(buffer)
    body = payload()
    body['documents'][0].update(filename='brd.pdf', content_type='application/pdf', content_base64=base64.b64encode(buffer.getvalue()).decode())
    blocks, _ = normalize(ExtractionRequest.model_validate(body).documents)
    assert 'Users shall sign in.' in blocks[0]['text']
