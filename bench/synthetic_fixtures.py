"""
Synthetic fixtures generator for testing the benchmark harness without exposing private data.
All texts are synthetic placeholders.
"""

SYNTHETIC_CHUNKS = [
    {
        "chunk_id": "syn_001",
        "conversation_id": "conv_target_1",
        "role": "assistant",
        "date": "2024-01-15",
        "text": "The distributed ledger architecture utilizes Byzantine Fault Tolerant consensus to achieve transaction finality without centralized authority.",
        "source": "synthetic_doc"
    },
    {
        "chunk_id": "syn_002",
        "conversation_id": "conv_target_1",
        "role": "user",
        "date": "2024-01-15",
        "text": "Explain how proof of stake validation prevents double spending attacks in peer to peer networks.",
        "source": "synthetic_doc"
    },
    {
        "chunk_id": "syn_003",
        "conversation_id": "conv_target_2",
        "role": "assistant",
        "date": "2024-03-20",
        "text": "La ricetta per preparare una crema pasticcera prevede latte fresco intero, tuorli d'uovo, zucchero semolato e amido di mais con scorza di limone.",
        "source": "synthetic_doc"
    },
    {
        "chunk_id": "syn_004",
        "conversation_id": "conv_distractor_1",
        "role": "assistant",
        "date": "2024-05-10",
        "text": "In relational database design third normal form requires that all attributes are functionally dependent only on the primary key.",
        "source": "synthetic_doc"
    }
]

SYNTHETIC_QUERIES = [
    {
        "query_id": "syn_q1",
        "target_conversation_id": "conv_target_1",
        "is_cross_lingual": False,
        "query": "How does Byzantine fault tolerance guarantee finality in decentralized transaction ledgers?"
    },
    {
        "query_id": "syn_q2",
        "target_conversation_id": "conv_target_2",
        "is_cross_lingual": False,
        "query": "Quali ingredienti tradizionali servono per addensare la crema per dolci?"
    }
]
