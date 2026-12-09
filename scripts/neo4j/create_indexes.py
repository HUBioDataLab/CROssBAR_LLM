"""Create the Neo4j full-text and vector indexes used by CROSSBAR LLM.

Run this script from the repository root:

    uv run python scripts/neo4j/create_indexes.py
"""

from crossbar_llm.agent_tools.config import Neo4jConfig
from crossbar_llm.agent_tools.neo4j_client import Neo4jClient


def main() -> None:
    client = Neo4jClient(cfg=Neo4jConfig())

    try:
        client.verify_db_connection()
        print("Connected to Neo4j.")

        print("Creating full-text indexes...")
        client.create_fulltext_indexes()

        print("Creating vector indexes...")
        client.create_vector_indexes(similarity_function="cosine")

        print("\nConfigured index status:")
        with client.driver.session(database=client.cfg.neo4j_db_name) as session:
            records = session.run(
                """
                SHOW INDEXES
                YIELD name, type, state, populationPercent
                WHERE type IN ['FULLTEXT', 'VECTOR']
                RETURN name, type, state, populationPercent
                ORDER BY type, name
                """
            )

            for record in records:
                print(
                    f"{record['name']}: "
                    f"type={record['type']}, "
                    f"state={record['state']}, "
                    f"population={record['populationPercent']}%"
                )

        print("\nIndex creation commands completed.")
    finally:
        client.close_driver()


if __name__ == "__main__":
    main()
