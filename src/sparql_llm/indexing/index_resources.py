"""Index the SPARQL endpoints documents (query examples, classes schemas, resources information) in LanceDB, with the
endpoints metadata used to validate queries. Run with `sparql-llm index`."""

import shutil
import time
from pathlib import Path

import httpx
import pandas as pd
from bs4 import BeautifulSoup
from langchain_core.documents import Document
from markdownify import markdownify
from rdflib import RDF, Dataset, Namespace

from sparql_llm import SparqlExamplesLoader, SparqlInfoLoader, SparqlVoidShapesLoader
from sparql_llm.config import SparqlEndpointLinks, settings
from sparql_llm.loaders.sparql_info_loader import GENERAL_INFO_DOC_TYPE
from sparql_llm.utils import EndpointsMetadataManager, logger
from sparql_llm.vectordb import count_docs, index_docs, index_model, metadata_file

SCHEMA = Namespace("http://schema.org/")

# The new index replaces the current one only if it has at least this ratio of its documents
MIN_SIZE_RATIO = 0.8
# Seconds to let searches started on the previous index finish before deleting it
SWAP_GRACE_SECONDS = 10


def load_schemaorg_description(endpoint: SparqlEndpointLinks) -> list[Document]:
    """Extract datasets descriptions from the schema.org metadata in homepage of the endpoint"""
    docs = []
    homepage_url = endpoint.get("homepage_url")
    try:
        if homepage_url:
            resp = httpx.get(
                homepage_url,
                headers={
                    # "User-Agent": "BgeeBot/1.0",
                    # Adding a user-agent to make it look like we are a google bot to trigger SSR on Bgee
                    "User-Agent": "Mozilla/5.0 (Linux; Android 6.0.1; Nexus 5X Build/MMB29P) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/41.0.2272.96 Mobile Safari/537.36 (compatible; Googlebot/2.1; +http://www.google.com/bot.html) X-Middleton/1",
                },
                timeout=10,
                follow_redirects=True,
            )
            if resp.status_code != 200:
                raise Exception(f"Failed to fetch the webpage: {resp.status_code}")
            # print(resp.text)

            # Parse HTML and find the JSON-LD script tag
            soup = BeautifulSoup(resp.content, "html.parser")
            json_ld_tags = soup.find_all("script", type="application/ld+json")
            if not json_ld_tags:
                raise Exception("No JSON-LD script tags found")

            g = Dataset()
            for json_ld_tag in json_ld_tags:
                json_ld_content = str(json_ld_tag.string)
                # print(json_ld_content, type(json_ld_content))
                if json_ld_content:
                    # TODO: error here now, even if JSON-LD is valid
                    g.parse(data=json_ld_content, format="json-ld")
                    # json_ld_content = json.loads(json_ld_content)
                    question = f"What are the general metadata about {endpoint.get('label')} resource? (description, creators, maintainers, license, dates, version, etc)"
                    docs.append(
                        Document(
                            page_content=question,
                            metadata={
                                "question": question,
                                "answer": json_ld_content,
                                # "answer": f"```json\n{json_ld_content}\n```",
                                "iri": homepage_url,
                                "endpoint_url": endpoint["endpoint_url"],
                                "doc_type": GENERAL_INFO_DOC_TYPE,
                            },
                        )
                    )

            # Concat all schema:description of all classes in the graph
            descs = set()
            # print(len(g))
            # print(g.serialize(format="turtle"))
            for s, _p, _o in g.triples((None, RDF.type, None)):
                for _sd, _pd, desc in g.triples((s, SCHEMA.description, None)):
                    descs.add(str(desc))

            if len(descs) == 0:
                raise Exception("No schema:description found in the JSON-LD script tag")
            question = f"What is the resource {endpoint.get('label')} about?"
            docs.append(
                Document(
                    page_content=question,
                    metadata={
                        "question": question,
                        "answer": "\n".join(descs),
                        "endpoint_url": endpoint["endpoint_url"],
                        "iri": homepage_url,
                        "doc_type": GENERAL_INFO_DOC_TYPE,
                    },
                )
            )
            # print("\n".join(descs))
    except Exception as e:
        print(f"Error while fetching schema.org metadata from {endpoint.get('label')}: {e}")
    return docs


# Which tools can I use for enrichment analysis?


def load_expasy_resources_infos(file: str = "expasy_resources_metadata.csv") -> list[Document]:
    """Get documents for all SIB expasy resources defined in expasy_resources_metadata.csv"""
    df = pd.read_csv(file)
    docs: list[Document] = []
    for _, row in df.iterrows():
        # Long description of the resource
        q = f"[{row['title']}]({row['url']}) ({row['category']}): {row['description']}"
        doc = Document(
            page_content=q,
            metadata={
                "question": q,
                "iri": row["url"],
                "doc_type": GENERAL_INFO_DOC_TYPE,
            },
        )
        docs.append(doc)

        # Short description and ontology terms
        if isinstance(row.get("ontology_terms"), str):
            q = f"[{row['title']}]({row['url']}) ({row['category']}): {row['short_description']}.\n\n{row['ontology_terms']}"
            doc = Document(
                page_content=q,
                metadata={
                    "question": q,
                    "iri": row["url"],
                    "doc_type": GENERAL_INFO_DOC_TYPE,
                },
            )
            docs.append(doc)

        # Info about the resource maintainers
        if isinstance(row.get("group_info"), str):
            q = f"[{row['title']}]({row['url']}): {markdownify(row['group_info'])} License: {row.get('license', 'not specified')}"
            detail_doc = Document(
                page_content=q,
                metadata={
                    "question": q,
                    "iri": row["url"],
                    "doc_type": GENERAL_INFO_DOC_TYPE,
                },
            )
            docs.append(detail_doc)

    q = "How many resources are there in the Expasy catalog?"
    docs.append(
        Document(
            page_content=q,
            # page_content=f"There are {len(df)} resources in the Expasy catalog",
            metadata={
                # "iri": row["url"],
                "question": q,
                "answer": str(len(df)),
                "doc_type": GENERAL_INFO_DOC_TYPE,
            },
        )
    )

    print(f"Extracted {len(docs)} documents from {file}")
    return docs


def load_docs(prefixes_map: dict[str, str]) -> list[Document]:
    """Load the documents to index: example queries, classes schemas and general information about the endpoints"""
    docs: list[Document] = []

    # Gets documents from the SPARQL endpoints
    for endpoint in settings.endpoints:
        print(f"\n  🔎 Getting metadata for {endpoint.get('label')} at {endpoint['endpoint_url']}")
        docs += SparqlExamplesLoader(
            endpoint["endpoint_url"],
            examples_file=endpoint.get("examples_file"),
        ).load()

        docs += SparqlVoidShapesLoader(
            endpoint["endpoint_url"],
            prefix_map=prefixes_map,
            void_file=endpoint.get("void_file"),
            examples_file=endpoint.get("examples_file"),
        ).load()

        docs += load_schemaorg_description(endpoint)
        # NOTE: we dont use the ontology for now, schema from shex is better
        # docs += load_ontology(endpoint)

        # NOTE: Manually add infos for UniProt since we cant retrieve it for now. Taken from https://www.uniprot.org/help/about
        if "sparql.uniprot.org" in endpoint["endpoint_url"]:
            uniprot_description_question = "What is the SIB resource UniProt about?"
            docs.append(
                Document(
                    page_content=uniprot_description_question,
                    metadata={
                        "question": uniprot_description_question,
                        "answer": """The Universal Protein Resource (UniProt) is a comprehensive resource for protein sequence and annotation data. The UniProt databases are the UniProt Knowledgebase (UniProtKB), the UniProt Reference Clusters (UniRef), and the UniProt Archive (UniParc). The UniProt consortium and host institutions EMBL-EBI, SIB and PIR are committed to the long-term preservation of the UniProt databases.

UniProt is a collaboration between the European Bioinformatics Institute (EMBL-EBI), the SIB Swiss Institute of Bioinformatics and the Protein Information Resource (PIR). Across the three institutes more than 100 people are involved through different tasks such as database curation, software development and support.

EMBL-EBI and SIB together used to produce Swiss-Prot and TrEMBL, while PIR produced the Protein Sequence Database (PIR-PSD). These two data sets coexisted with different protein sequence coverage and annotation priorities. TrEMBL (Translated EMBL Nucleotide Sequence Data Library) was originally created because sequence data was being generated at a pace that exceeded Swiss-Prot's ability to keep up. Meanwhile, PIR maintained the PIR-PSD and related databases, including iProClass, a database of protein sequences and curated families. In 2002 the three institutes decided to pool their resources and expertise and formed the UniProt consortium.

The UniProt consortium is headed by Alex Bateman, Alan Bridge and Cathy Wu, supported by key staff, and receives valuable input from an independent Scientific Advisory Board.
""",
                        "endpoint_url": endpoint["endpoint_url"],
                        "iri": "http://www.uniprot.org/help/about",
                        "doc_type": GENERAL_INFO_DOC_TYPE,
                    },
                )
            )

    # Add some documents for general information about the resources
    docs += SparqlInfoLoader(
        settings.endpoints,
        source_iri=settings.app_website_url,
        service_label=settings.app_name,
        org_label=f"from the {settings.app_org}",
    ).load()

    if settings.resources_metadata_file:
        try:
            docs += load_expasy_resources_infos(settings.resources_metadata_file)
        except Exception as _e:
            print(f"Skipping loading resources metadata from {settings.resources_metadata_file}")

    return docs


def build_index(path: str | None = None) -> None:
    """Fetch the endpoints metadata and documents, and (re)build the index in `path` (default: the current index)"""
    path = path or settings.lancedb_path
    metadata = EndpointsMetadataManager(settings.endpoints, metadata_file(path))
    metadata.refresh()
    index_docs(load_docs(metadata.prefixes_map), path)


def reindex(min_ratio: float = MIN_SIZE_RATIO) -> None:
    """Build a new index alongside the current one, and replace the current one with it if it is healthy: at least
    `min_ratio` times its documents. A running API uses the new index and its endpoints metadata without restart"""
    index = Path(settings.lancedb_path)
    new_index, old_index = index.with_name(f"{index.name}-tmp"), index.with_name(f"{index.name}-old")
    shutil.rmtree(new_index, ignore_errors=True)
    logger.info(f"📊 Building the new index in {new_index}...")
    build_index(str(new_index))

    # Checked first, connecting to a missing index creates its folder
    new_count, current_count = count_docs(str(new_index)), count_docs() if index.is_dir() else 0
    logger.info(f"📄 New index: {new_count} documents · current index: {current_count} documents")
    if not new_count or new_count < min_ratio * current_count:
        shutil.rmtree(new_index)
        raise RuntimeError(
            f"❌ The new index has less than {min_ratio} times the documents of the current index, keeping the current one"
        )

    # Tables not built here (e.g. entities) are moved to the new index, then the folders are swapped
    for table in index.glob("*.lance"):
        if not (new_index / table.name).exists():
            table.rename(new_index / table.name)
    shutil.rmtree(old_index, ignore_errors=True)
    if index.exists():
        index.rename(old_index)
    new_index.rename(index)
    logger.info(f"🔀 Replaced {index} with the new index")
    if old_index.exists():
        time.sleep(SWAP_GRACE_SECONDS)
        shutil.rmtree(old_index)
    logger.info("✅ Index updated")


def ensure_index() -> None:
    """Build the index when it is missing, empty, or built with another embedding model. Errors are logged, so the
    servers still start: the search tools return an error until the index is built"""
    try:
        model = index_model()
        if model and model != settings.embedding_model:
            logger.info(f"Index built with {model}, rebuilding it with {settings.embedding_model}")
        if not count_docs() or model != settings.embedding_model:
            logger.info(f"📊 Building the index in {settings.lancedb_path}...")
            build_index()
        else:
            # Fetched when missing from the index folder, e.g. index built by a previous version
            _ = EndpointsMetadataManager(settings.endpoints, metadata_file()).prefixes_map
            logger.info(f"✅ Using the index in {settings.lancedb_path} with {count_docs()} documents")
    except Exception as e:
        logger.error(f"⚠️ Error checking or building the index: {e}")


# # Not used anymore
# from langchain.text_splitter import RecursiveCharacterTextSplitter
# def load_ontology(endpoint: dict[str, str]) -> list[Document]:
#     """Get documents from the OWL ontology URL given for each SPARQL endpoint."""
#     if "ontology" not in endpoint:
#         return []
#     # g = Dataset(store="Oxigraph")
#     g = Dataset()
#     try:
#         # Hackity hack to handle UniProt ontology in XML format but with .owl extension
#         g.parse(endpoint["ontology"], format="ttl")
#     except Exception:
#         g.parse(endpoint["ontology"], format="xml")

#     ontology_chunk_size = 3000
#     ontology_chunk_overlap = 200

#     # Chunking the ontology is done here
#     text_splitter = RecursiveCharacterTextSplitter(
#         chunk_size=ontology_chunk_size, chunk_overlap=ontology_chunk_overlap
#     )
#     splits = text_splitter.create_documents([g.serialize(format="ttl")])

#     docs = [
#         Document(
#             page_content=split.page_content,
#             metadata={
#                 "question": split.page_content,
#                 "answer": "",
#                 "endpoint_url": endpoint["endpoint_url"],
#                 "iri": endpoint["ontology"],
#                 "doc_type": "ontology",
#             },
#         )
#         for split in splits
#     ]
#     print(f"Extracted {len(docs)} chunks for {endpoint['label']} ontology")
#     return docs
