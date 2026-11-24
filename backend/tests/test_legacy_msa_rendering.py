from docx import Document

from app.services import document_service as docs


def test_legacy_contract_pdf_keeps_article_numbers_and_omits_empty_headings(tmp_path):
    html = docs._parse_markdown(
        '# Master Services Agreement\n\n1. Definitions\n\n   # \n\n3. Fees\n\n24. Beneficiaries',
        tmp_path,
    )
    assert '<ol start="3">' in html
    assert '<ol start="24">' in html
    assert '<p>#</p>' not in html


def test_legacy_contract_word_uses_existing_numbers_without_a_second_counter(tmp_path, monkeypatch):
    path = tmp_path / 'MSA-2024.md'
    path.write_text('# Master Services Agreement\n\n3. FEES\n\n24. BENEFICIARIES')
    monkeypatch.setattr(docs, 'resolve_msa_path', lambda _filename, _organization=None: path)
    doc = Document()
    docs.docx_theme.apply_styles(doc, docs.HOYACK)
    docs._append_msa(doc, 'MSA-2024.md')
    numbered = [p for p in doc.paragraphs if p.text.startswith(('3.', '24.'))]
    assert [p.text for p in numbered] == ['3. FEES', '24. BENEFICIARIES']
    assert all(p.style.name != 'List Number' for p in numbered)


def test_legacy_contract_fills_legal_entity_address_and_contact_from_client():
    from app.models import Client

    # Original 2024 party paragraph and signature table, independent of mounted docs.
    template = 'This Master Services Agreement (the “Agreement”), dated as of \\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_ (the “Effective Date”), is by and between  Hoyack LLC, a TEXAS LLC with offices located at 118 Broadway, \\#221, San Antonio TX 78205 (“Hoyack”), and \\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_, a \\_\\_\\_\\_\\_\\_\\_\\_  \\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_ with offices located at \\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_\\_ (“Customer”).\n\n| Customer | Hoyack LLC |\n| :---- | :---- |\n| **Name:** | **Name:** Brandon Cross |\n|  |  |\n| **Title:** | **Title:** CEO |\n|  |  |\n| **Signature:** | **Signature:** |\n|  |  |\n'
    client = Client(company_name='MAREK', legal_name='Marek Brothers Holdings, LLC',
                    entity_type='limited liability company', formation_jurisdiction='Delaware',
                    address='3539 Oak Forest Drive, Houston, TX 77018',
                    contact_name='John Senneff', contact_title='Chief Information Officer')
    result = docs._populate_msa_customer_fields(template, client)
    assert 'and Marek Brothers Holdings, LLC, a Delaware limited liability company' in result
    assert 'with offices located at 3539 Oak Forest Drive, Houston, TX 77018' in result
    assert '| **Name:** John Senneff | **Name:** Brandon Cross |' in result
    assert '| **Title:** Chief Information Officer | **Title:** CEO |' in result
    assert '| Marek Brothers Holdings, LLC | Hoyack LLC |' in result
