"""Слайс 2: нарезка, загрузка, поиск с порогом. Эмбеддинги поддельные (без сети)."""

from types import SimpleNamespace

from app import kb
from app.embeddings import FakeEmbedder, OpenAIEmbedder
from app.llm import spent_today

E = FakeEmbedder()
PAGES = [
    {"url": "https://bluewhiteagency.com/ru/ai-search-optimization/", "lang": "ru", "kind": "service",
     "title": "GEO", "text": "## Цены GEO\nПродвижение в нейросетях GEO стоит от 900 € в месяц.\n"
                             "Анализ AI-ответов ChatGPT Perplexity Gemini для вашего бренда в Европе."},
    {"url": "https://bluewhiteagency.com/ru/b2b-lead-generation/linkedin-outreach/", "lang": "ru",
     "kind": "service", "title": "LinkedIn outreach",
     "text": "## Сколько стоит LinkedIn outreach\nLinkedIn outreach стоит от 1 200 € в месяц, подписки отдельно."},
]


def test_chunks_are_bounded_and_overlap():
    long = {"url": "u", "lang": "ru", "kind": "blog", "title": "T",
            "text": "\n".join(f"Строка номер {i} про B2B лидогенерацию и холодные письма." for i in range(300))}
    chunks = kb.chunk_page(long)
    assert len(chunks) > 3
    assert all(c["tokens"] <= kb.CHUNK_TOKENS + 40 for c in chunks)  # + заголовок и адрес
    last_line_of_first = chunks[0]["text"].splitlines()[-1]
    assert last_line_of_first in chunks[1]["text"]  # перекрытие


def test_one_huge_line_is_split():
    page = {"url": "u", "lang": "en", "kind": "blog", "title": "T", "text": "word " * 3000}
    assert all(c["tokens"] <= kb.CHUNK_TOKENS + 40 for c in kb.chunk_page(page))


def test_search_finds_price_with_url():
    kb.ingest(PAGES, embedder=E)
    hits = kb.search("сколько стоит LinkedIn outreach", threshold=0.3, embedder=E)
    assert hits and "1 200 €" in hits[0]["text"]
    assert hits[0]["url"].endswith("/linkedin-outreach/")


def test_off_topic_below_threshold_is_empty():
    kb.ingest(PAGES, embedder=E)
    assert kb.search("рецепт борща с говядиной", threshold=0.3, embedder=E) == []


def test_reingest_replaces_namespace_without_duplicates():
    n1 = kb.ingest(PAGES, embedder=E)
    n2 = kb.ingest(PAGES + PAGES, embedder=E)
    assert n1 == n2
    assert len(kb.search("GEO", top_k=50, threshold=-1, embedder=E)) == n1


def test_faq_file_is_parsed_with_source(tmp_path):
    f = tmp_path / "faq.md"
    f.write_text("# FAQ\n\n## Сколько стоит GEO?\nОт 900 € в месяц.\nИсточник: https://bluewhiteagency.com/ru/ai-search-optimization/\n")
    pages = kb.faq_pages(f)
    assert pages == [{"url": "https://bluewhiteagency.com/ru/ai-search-optimization/", "lang": "ru", "kind": "faq",
                      "title": "Сколько стоит GEO?",
                      "text": "От 900 € в месяц.\nИсточник: https://bluewhiteagency.com/ru/ai-search-optimization/"}]


def test_openai_embedder_records_cost_in_daily_ledger():
    class FakeClient:
        class embeddings:
            @staticmethod
            def create(model, input):
                return SimpleNamespace(usage=SimpleNamespace(total_tokens=1_000_000),
                                       data=[SimpleNamespace(index=i, embedding=[0.0] * 1536) for i in range(len(input))])
    OpenAIEmbedder(client=FakeClient()).embed(["a", "b"])
    assert spent_today() == 0.02
