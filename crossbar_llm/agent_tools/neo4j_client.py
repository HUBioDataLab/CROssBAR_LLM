from neo4j import GraphDatabase, Query
from .config import Neo4jConfig, VectorMappings, FullTextIndexMappings, Neo4jResultFormattingConfig
from pydantic import validate_call
from typing_extensions import Self
from typing import Any

import os
import json
import re
import neo4j
from pathlib import Path


from .logging_config import get_logger, log_execution_time

logger = get_logger(__name__)

node_properties_query = """
CALL apoc.meta.data()
YIELD label, other, elementType, type, property
WHERE NOT type = "RELATIONSHIP" AND elementType = "node"
WITH label AS nodeLabels, collect({property:property, type:type}) AS properties
RETURN {labels: nodeLabels, properties: properties} AS output
"""

rel_properties_query = """
CALL apoc.meta.data()
YIELD label, other, elementType, type, property
WHERE NOT type = "RELATIONSHIP" AND elementType = "relationship"
WITH label AS nodeLabels, collect({property:property, type:type}) AS properties
RETURN {type: nodeLabels, properties: properties} AS output
"""

node_query = """
CALL apoc.meta.data()
YIELD label, other, elementType, type, property
WHERE NOT type = "RELATIONSHIP" AND elementType = "node"
WITH collect(distinct label) AS nodeLabels
RETURN {labels: nodeLabels} AS output
"""

rel_query = """
CALL apoc.meta.data()
YIELD label, other, elementType, type, property
WHERE type = "RELATIONSHIP" AND elementType = "node"
UNWIND other AS other_node
RETURN "(:" + label + ")-[:" + property + "]->(:" + toString(other_node) + ")" AS output
"""


class Neo4jClient:
    def __init__(
        self,
        cfg: Neo4jConfig,
        reset_schema: bool = False,
        create_vector_indexes: bool = False,
        delete_vector_indexes: bool = False,
        create_fulltext_indexes: bool = False,
        delete_fulltext_indexes: bool = False,

    ):

        self.cfg = cfg
        self.file_path = Path(__file__).resolve().parent / "graph_schema.json"

        self.driver = GraphDatabase.driver(
            self.cfg.neo4j_uri, auth=(self.cfg.neo4j_usr, self.cfg.neo4j_password)
        )

        self.vector_mappings = VectorMappings()
        logger.debug(
            "Vector index mappings loaded successfully",
            event_type="config_load",
            component="Neo4jClient.__init__",
        )

        self.fulltext_index_mappings = FullTextIndexMappings()
        logger.debug(
            "Full-text index mappings loaded successfully",
            event_type="config_load",
            component="Neo4jClient.__init__",
        )

        startup_actions = (
            (reset_schema, self.reset_db_schema),
            (create_vector_indexes, self.create_vector_indexes),
            (delete_vector_indexes, self.delete_vector_indexes),
            (create_fulltext_indexes, self.create_fulltext_indexes),
            (delete_fulltext_indexes, self.delete_fulltext_indexes),
        )

        for should_run, action in startup_actions:
            if should_run:
                logger.info(
                    "Running Neo4j startup action",
                    event_type="startup_action",
                    component="Neo4jClient.__init__",
                    action=action.__name__
                )
                action()
        

        logger.info(
            "Neo4jClient initialized successfully",
            event_type="initialization",
            component="Neo4jClient.__init__",
            graph_schema_path=self.file_path,
            create_vector_indexes=create_vector_indexes,
            delete_vector_indexes=delete_vector_indexes,
            create_fulltext_indexes=create_fulltext_indexes,
            delete_fulltext_indexes=delete_fulltext_indexes
        )

    def close_driver(self) -> None:
        if getattr(self, "driver", None) is not None:
            self.driver.close()
            logger.info(
                "Neo4j driver closed successfully",
                event_type="driver_close",
                component="Neo4jClient.close_driver"
            )

    @log_execution_time(logger, component="Neo4jClient.create_graph_schema_variables")
    def create_graph_schema_variables(self) -> dict:

        # Check if the graph schema file already exists
        if os.path.isfile(self.file_path):
            with open(self.file_path) as fp:
                return json.load(fp)
            
            logger.debug(
                "Loaded graph schema from cache file",
                event_type="graph_schema_cache_load",
                component="Neo4jClient.create_graph_schema_variables"
            )

        else:
            # If graph schema file does not exist, query the database to create it
            logger.info(
                "Graph schema cache missing, rebuilding from database",
                event_type="graph_schema_rebuild_started",
                component="Neo4jClient.create_graph_schema_variables"
            )

            with self.driver.session(
                database=self.cfg.neo4j_db_name,
                default_access_mode=neo4j.READ_ACCESS
            ) as session:
                node_property_records = session.run(node_properties_query)
                node_property_results = [res["output"] for res in node_property_records]

                node_result_records = session.run(node_query)
                node_results = [res["output"] for res in node_result_records]

                edge_property_records = session.run(rel_properties_query)
                edge_property_results = [res["output"] for res in edge_property_records]

                edge_result_records = session.run(rel_query)
                edge_results = [res["output"] for res in edge_result_records]

                schema = {
                    "nodes": node_results,
                    "node_properties": node_property_results,
                    "edges": edge_results,
                    "edge_properties": edge_property_results,
                }

                # Save the schema to a JSON file for future use
                with open(self.file_path, "w") as fp:
                    json.dump(schema, fp)
                
                logger.info(
                    "Graph schema rebuilt and saved",
                    event_type="graph_schema_rebuild_completed",
                    component="Neo4jClient.create_graph_schema_variables",
                    node_count=len(node_results),
                    edge_count=len(edge_results),
                    schema_file_path=self.file_path
                )

                return schema

    def reset_db_schema(self):
        if os.path.isfile(self.file_path):
            os.remove(self.file_path)
            logger.info(
                "Removed cached graph schema file",
                event_type="graph_schema_cache_reset",
                component="Neo4jClient.reset_db_schema",
                schema_file_path=self.file_path
            )

    def get_db_version(self):
        if os.path.isfile(self.file_path):
            with open(self.file_path) as fp:
                data = json.load(fp)
                if data.get("db_version"):
                    logger.debug(
                        "Retrieved database version from cache",
                        event_type="db_version_loaded_from_cache",
                        component="Neo4jClient.get_db_version",
                        schema_file_path=self.file_path
                    )
                    return data["db_version"]
        
        _ = self.create_graph_schema_variables()
        with open(self.file_path) as fp:
            data = json.load(fp)
        
        with self.driver.session(
            database=self.cfg.neo4j_db_name,
            default_access_mode=neo4j.READ_ACCESS
        ) as session:
            query = "CALL dbms.components() YIELD name, versions, edition UNWIND versions AS version RETURN version"
            record = session.run(query)

            version = record.single().data()["version"]
            
            # Update the schema file with the version
            with open(self.file_path, "r+") as fp:
                data = json.load(fp)
                data["db_version"] = version
                fp.seek(0)
                json.dump(data, fp)
            
            logger.info(
                "Retrieved database version from Neo4j and updated cache",
                event_type="db_version_retrieved_and_cached",
                component="Neo4jClient.get_db_version",
                db_version=version,
                schema_file_path=self.file_path
            )
            return version

    @validate_call
    def remove_embedding_attribute(
        self,
        data: dict,
        embedding_aliases: set[str] | None = None,
    ) -> dict:
        """
        Remove embedding fields from a Neo4j result dictionary in place.

        A field is removed when its normalized key contains ``"embedding"``
        or matches an alias previously identified from the Cypher query.
        Nested dictionaries and direct collections of dictionaries are
        processed recursively.

        Args:
            data:
                Neo4j result dictionary to clean. The dictionary is modified
                in place.
            embedding_aliases:
                Normalized output aliases that represent embedding properties.
                For example, ``{"vector"}`` when the query contains
                ``RETURN node.embedding AS vector``.

        Returns:
            The same result dictionary after embedding fields have been removed.
        """

        embedding_aliases = embedding_aliases or set()
        keys_to_delete = set()

        for key, value in data.items():
            normalized_key = self._normalize_cypher_key(str(key))

            is_embedding_field = (
                "embedding" in normalized_key
                or normalized_key in embedding_aliases
            )

            if is_embedding_field:
                keys_to_delete.add(key)

            elif isinstance(value, dict):
                data[key] = self.remove_embedding_attribute(
                    data=value,
                    embedding_aliases=embedding_aliases
                )

            elif isinstance(value, (list, tuple, set)):
                data[key] = [
                    self.remove_embedding_attribute(
                        data=item,
                        embedding_aliases=embedding_aliases
                    )
                    if isinstance(item, dict)
                    else item
                    for item in value
                ]

        for k in keys_to_delete:
            del data[k]

        logger.debug(
            "Removed embedding attributes from query result",
            event_type="embedding_attribute_removal",
            component="Neo4jClient.remove_embedding_attribute",
            cleaned_data=data,
            removed_keys=sorted(keys_to_delete)
        )

        return data

    @validate_call
    def _normalize_cypher_key(self, key: str) -> str:
        """
        Normalize a Cypher property name or output alias for comparison.

        The final component after a dot is selected, surrounding whitespace
        and backticks are removed, and the result is converted to lowercase.

        Args:
            key:
                Cypher property name or output alias, such as
                ``"relation.pubmed_ids"`` or ```publication evidence```.

        Returns:
            The normalized final key component.
        """

        final_component = key.rsplit(".", maxsplit=1)[-1]

        return (
            final_component
            .strip()
            .strip("`")
            .casefold()
        )

    @validate_call
    def extract_embedding_aliases(self, query: str) -> set[str]:
        """
        Extract aliases assigned directly to embedding properties.

        For example, ``RETURN protein.embedding AS vector`` produces
        ``{"vector"}``. Matching is limited to direct property aliases;
        embedding properties wrapped in functions or passed through multiple
        aliasing steps may not be detected.

        Args:
            query:
                Cypher query to inspect.

        Returns:
            A set containing normalized output aliases for embedding fields.
        """

        aliases: set[str] = set()

        for match in Neo4jResultFormattingConfig.EMBEDDING_ALIAS_PATTERN.finditer(query):
            property_name = self._normalize_cypher_key(
                match.group("property")
            )
            alias = self._normalize_cypher_key(
                match.group("alias")
            )

            if "embedding" in property_name:
                aliases.add(alias)

        logger.debug(
            "Extracted embedding aliases from Cypher query",
            event_type="embedding_aliases_extracted",
            component="Neo4jClient.extract_embedding_aliases",
            alias_exist=True if aliases else False,
            aliases=sorted(aliases),
        )

        return aliases


    @validate_call
    def extract_pmid_aliases(self, query: str) -> dict[str, str]:
        """
        Map aliased PMID output fields to their original property names.

        For example, ``RETURN relation.pubmed_ids AS evidence`` produces
        ``{"evidence": "pubmed_ids"}``. Matching is limited to direct property
        aliases.

        Args:
            query:
                Cypher query to inspect.

        Returns:
            A dictionary mapping each normalized output alias to its normalized
            PMID property name.
        """

        aliases: dict[str, str] = {}

        for match in Neo4jResultFormattingConfig.PMID_ALIAS_PATTERN.finditer(query):
            property_name = self._normalize_cypher_key(
                match.group("property")
            )
            alias = self._normalize_cypher_key(
                match.group("alias")
            )

            if property_name in Neo4jResultFormattingConfig.PMID_KEYS:
                aliases[alias] = property_name

        logger.debug(
            "Extracted PMID aliases from Cypher query",
            event_type="pmid_aliases_extracted",
            component="Neo4jClient.extract_pmid_aliases",
            alias_exist=True if aliases else False,
            aliases=aliases,
        )

        return aliases

    @validate_call
    def add_pmid_curie_prefix(
        self,
        data: dict,
        pmid_aliases: dict[str, str] | None = None,
    ) -> dict[str, Any]:

        """
        Format PMID values in a Neo4j result dictionary in place.

        Fields are treated as PMID fields when their normalized key is listed
        in ``PMID_KEYS`` or matches an alias extracted from the Cypher query.
        Integer and numeric-string values are converted to the ``<prefix><sep><id>``
        CURIE format. Nested dictionaries and direct collections of
        dictionaries are processed recursively.

        Args:
            data:
                Neo4j result dictionary to format. The dictionary is modified
                in place.
            pmid_aliases:
                Mapping from normalized output aliases to their original PMID
                property names.

        Returns:
            The same result dictionary with recognized PMID values formatted.
        """

        pmid_aliases = pmid_aliases or {}

        for key, value in data.items():
            normalized_key = self._normalize_cypher_key(key)

            is_pmid_field = (
                normalized_key in Neo4jResultFormattingConfig.PMID_KEYS
                or
                normalized_key in pmid_aliases
            )

            if is_pmid_field:
                data[key] = self._format_pmid_value(value)
                continue

            if isinstance(value, dict):
                data[key] = self.add_pmid_curie_prefix(
                    data=value,
                    pmid_aliases=pmid_aliases
                )


            elif isinstance(value, (list, tuple, set)):
                data[key] = [
                    self.add_pmid_curie_prefix(
                        data=item,
                        pmid_aliases=pmid_aliases
                    )
                    if isinstance(item, dict)
                    else item
                    for item in value
                ]

        return data
    
    @validate_call
    def _format_pmid_value(self, value: Any, prefix: str = "PMID", sep: str = ":") -> Any:
        """
        Format one PMID value or collection of PMID values as CURIEs.

        Integer values and strings containing only digits are converted to
        ``<prefix><sep><value>``. Lists and tuples are processed recursively.

        Args:
            value:
                PMID value or collection of PMID values to format.
            prefix:
                Identifier prefix. Defaults to ``"PMID"``.
            sep:
                Separator between the prefix and identifier. Defaults to ``":"``.

        Returns:
            The formatted value, preserving list and tuple container types.
        """

        if isinstance(value, list):
            return [
                self._format_pmid_value(item)
                for item in value
            ]

        if isinstance(value, tuple):
            return tuple(
                self._format_pmid_value(item)
                for item in value
            )

        if isinstance(value, int) and not isinstance(value, bool):
            return f"{prefix}{sep}{value}"

        if isinstance(value, str) and value.strip().isdigit():
            return f"{prefix}{sep}{value.strip()}"


        return value
        
    @log_execution_time(logger, component="Neo4jClient.create_vector_indexes")
    @validate_call
    def create_vector_indexes(self, similarity_function: str = "cosine") -> bool:
        logger.info(
            "Creating vector indexes in Neo4j",
            event_type="vector_index_creation_started",
            component="Neo4jClient.create_vector_indexes",
            similarity_function=similarity_function
        )

        with self.driver.session(
            database=self.cfg.neo4j_db_name,
            default_access_mode=neo4j.WRITE_ACCESS
        ) as session:

            for node_label, index_config in self.vector_mappings.model_dump(exclude_none=True).items():
                if isinstance(index_config, list):
                    for config in index_config:

                        logger.debug(
                            "Creating vector index for node label",
                            event_type="vector_index_creation",
                            component="Neo4jClient.create_vector_indexes",
                            node_label=node_label,
                            index_name=config["index_name"],
                            property_name=config["property_name"],
                            vector_size=config["vector_size"]
                        )

                        query = f"""
                        CREATE VECTOR INDEX {config["index_name"]} IF NOT EXISTS
                        FOR (m:{node_label})
                        ON m.{config["property_name"]}
                        OPTIONS {{indexConfig: {{
                        `vector.dimensions`: {config["vector_size"]},
                        `vector.similarity_function`: '{similarity_function}'
                        }}}}
                        """
                        _ = session.run(query)

                        logger.info(
                            "Created vector index for node label",
                            event_type="vector_index_created",
                            component="Neo4jClient.create_vector_indexes",
                            node_label=node_label,
                            index_name=config["index_name"],
                            property_name=config["property_name"],
                            vector_size=config["vector_size"]
                        )

                else:

                    logger.debug(
                        "Creating vector index for node label",
                        event_type="vector_index_creation",
                        component="Neo4jClient.create_vector_indexes",
                        node_label=node_label,
                        index_name=index_config["index_name"],
                        property_name=index_config["property_name"],
                        vector_size=index_config["vector_size"],
                        similarity_function=similarity_function
                    )

                    query = f"""
                    CREATE VECTOR INDEX {index_config["index_name"]} IF NOT EXISTS
                    FOR (m:{node_label})
                    ON m.{index_config["property_name"]}
                    OPTIONS {{indexConfig: {{
                    `vector.dimensions`: {index_config["vector_size"]},
                    `vector.similarity_function`: '{similarity_function}'
                    }}}}
                    """
                    _ = session.run(query)

                    logger.info(
                        "Created vector index for node label",
                        event_type="vector_index_created",
                        component="Neo4jClient.create_vector_indexes",
                        node_label=node_label,
                        index_name=index_config["index_name"],
                        property_name=index_config["property_name"],
                        vector_size=index_config["vector_size"]
                    )

        return True

    @log_execution_time(logger, component="Neo4jClient.delete_vector_indexes")
    def delete_vector_indexes(self) -> bool:
        logger.info(
            "Deleting vector indexes in Neo4j",
            event_type="vector_index_deletion_started",
            component="Neo4jClient.delete_vector_indexes"
        )

        with self.driver.session(
            database=self.cfg.neo4j_db_name,
            default_access_mode=neo4j.WRITE_ACCESS
        ) as session:
            
            query = """
            SHOW VECTOR INDEXES YIELD name
            RETURN name
            """
            records = session.run(query)

            indexes = []
            for res in records:
                indexes.append(res.data()["name"])

            for vector_index in indexes:
                query = f"""
                DROP INDEX {vector_index}
                """
                session.run(query).consume()

                logger.debug(
                    "Deleted vector index",
                    event_type="vector_index_deleted",
                    component="Neo4jClient.delete_vector_indexes",
                    index_name=vector_index
                )
        
        logger.info(
            "Completed deletion of vector indexes",
            event_type="vector_index_deletion_completed",
            component="Neo4jClient.delete_vector_indexes",
            deleted_index_count=len(indexes),
            indexes_deleted=sorted(indexes)
        )

        return True
    
    @log_execution_time(logger, component="Neo4jClient.create_fulltext_indexes")
    def create_fulltext_indexes(self) -> bool:

        logger.info(
            "Creating full-text indexes in Neo4j",
            event_type="fulltext_index_creation_started",
            component="Neo4jClient.create_fulltext_indexes"
        )

        with self.driver.session(
            database=self.cfg.neo4j_db_name,
            default_access_mode=neo4j.WRITE_ACCESS
        ) as session:
            
            for node_label, index_config in self.fulltext_index_mappings.model_dump(exclude_none=True).items():
                
                query = f"""
                CREATE FULLTEXT INDEX {index_config["index_name"]} IF NOT EXISTS
                FOR (n:{node_label}) ON EACH [n.{index_config["property_name"]}]
                OPTIONS {{ 
                indexConfig: {{
                    `fulltext.analyzer`: '{index_config["fulltext_analyzer"]}'
                    }}
                }}
                """
                _ = session.run(query)

                logger.debug(
                    "Created full-text index for node label",
                    event_type="fulltext_index_created",
                    component="Neo4jClient.create_fulltext_indexes",
                    node_label=node_label,
                    index_name=index_config["index_name"],
                    property_name=index_config["property_name"],
                    fulltext_analyzer=index_config["fulltext_analyzer"]
                )
        
        logger.info(
            "Completed creation of full-text indexes",
            event_type="fulltext_index_creation_completed",
            component="Neo4jClient.create_fulltext_indexes",
            created_index_count=len(self.fulltext_index_mappings.model_dump(exclude_none=True)),
            indexes_created=sorted([config["index_name"] for config in self.fulltext_index_mappings.model_dump(exclude_none=True).values()])
        )

        return True
    
    @log_execution_time(logger, component="Neo4jClient.delete_fulltext_indexes")
    def delete_fulltext_indexes(self) -> bool:

        logger.info(
            "Deleting full-text indexes in Neo4j",
            event_type="fulltext_index_deletion_started",
            component="Neo4jClient.delete_fulltext_indexes"
        )

        with self.driver.session(
            database=self.cfg.neo4j_db_name,
            default_access_mode=neo4j.WRITE_ACCESS
        ) as session:
            query = f"""
            SHOW FULLTEXT INDEXES YIELD name
            RETURN name
            """
            records = session.run(query)

            indexes = []
            for res in records:
                indexes.append(res.data()["name"])

            for fulltext_index in indexes:
                query = f"""
                DROP INDEX {fulltext_index}
                """
                session.run(query).consume()

                logger.debug(
                    "Deleted full-text index",
                    event_type="fulltext_index_deleted",
                    component="Neo4jClient.delete_fulltext_indexes",
                    index_name=fulltext_index
                )
        
        logger.info(
            "Completed deletion of full-text indexes",
            event_type="fulltext_index_deletion_completed",
            component="Neo4jClient.delete_fulltext_indexes",
            deleted_index_count=len(indexes),
            indexes_deleted=sorted(indexes)
        )

        return True
    
    def verify_db_connection(self) -> bool:
        logger.info(
            "Verifying database connection",
            event_type="db_connection_verification_started",
            component="Neo4jClient.verify_db_connection"
        )

        self.driver.verify_connectivity(database=self.cfg.neo4j_db_name)
        logger.info(
            "Database connection verified successfully",
            event_type="db_connection_verification_completed",
            component="Neo4jClient.verify_db_connection"
        )
        return True
    
    @log_execution_time(logger, component="Neo4jClient.execute_query")
    def execute_query(
        self,
        query: str,
        top_k: int = 10,
        disable_limit: bool = False,
        parameters: dict[str, Any] | None = None,
    ) -> list[Any] | str:
        """
        Execute a Cypher query against the Neo4j database and return the results.

        Args:
            query: The Cypher query to be executed.
            top_k: The maximum number of results to return.
            disable_limit: Whether to disable the limit clause.
            parameters: Optional parameters to pass safely to the Neo4j query.

        Returns:
            A list of dictionaries representing the query results, or an error message string.
        """
        logger.debug(
            "Executing Cypher query",
            event_type="query_execution_started",
            component="Neo4jClient.execute_query",
            query=query,
            top_k=top_k,
            disable_limit=disable_limit
        )
        regex_pattern = r"\bLIMIT\s+\d+\b"
        if disable_limit:
            query = re.sub(regex_pattern, "", query.strip()).strip()
        elif "show" in query.lower():
            query = query.strip()
        elif "LIMIT" in query:
            logger.debug(
                "Query already contains a LIMIT clause, replacing it with the specified top_k value",
                event_type="query_limit_replacement",
                component="Neo4jClient.execute_query",
                original_query=query,
                top_k=top_k
            )
            regex_pattern = r"\bLIMIT\s+\d+\b"
            query = re.sub(regex_pattern, f" LIMIT {top_k}", query.strip())
        else:
            query = query.strip() + f" LIMIT {top_k}"

        timed_query = Query(
            text=query,
            timeout=self.cfg.neo4j_query_timeout
        )

        # extract pmid and embedding aliases
        pmid_aliases = self.extract_pmid_aliases(query)
        embedding_aliases = self.extract_embedding_aliases(query)

        with self.driver.session(
            database=self.cfg.neo4j_db_name,
            default_access_mode=neo4j.READ_ACCESS,
            ) as session:
            try:
                if parameters is None:
                    records = session.run(timed_query)
                else:
                    records = session.run(timed_query, parameters)

                # Remove embedding fields and format PMID values in query results
                results = []
                for res in records:
                    data = res.data()
                    data = self.remove_embedding_attribute(data, embedding_aliases)
                    data = self.add_pmid_curie_prefix(data, pmid_aliases)
                    results.append(data)

                if not results:
                    logger.warning(
                        "Executed Cypher query does not return any results",
                        event_type="query_execution_completed_no_results",
                        component="Neo4jClient.execute_query",
                        query=query
                    )

                logger.info(
                    "Executed Cypher query successfully",
                    event_type="query_execution_completed",
                    component="Neo4jClient.execute_query",
                    query=query,
                    top_k=top_k,
                    result_count=len(results)
                )
                return results

            except neo4j.exceptions.CypherSyntaxError as e:
                logger.error(
                    "Cypher syntax error during query execution",
                    event_type="query_execution_error",
                    component="Neo4jClient.execute_query",
                    query=query,
                    error_type=type(e).__name__,
                    error_message=str(e)
                )
                return f"Cypher Syntax Error: {str(e)}"

            except neo4j.exceptions.CypherTypeError as e:
                logger.error(
                    "Cypher type error during query execution",
                    event_type="query_execution_error",
                    component="Neo4jClient.execute_query",
                    query=query,
                    error_type=type(e).__name__,
                    error_message=str(e)
                )
                return f"Cypher Type Error: {str(e)}"

            except neo4j.exceptions.DatabaseError as e:
                logger.error(
                    "Database error during query execution",
                    event_type="query_execution_error",
                    component="Neo4jClient.execute_query",
                    query=query,
                    error_type=type(e).__name__,
                    error_message=str(e)
                )
                return f"The database failed to service the request: {str(e)}"

            except neo4j.exceptions.Neo4jError as e:
                if e.code in {
                    "Neo.ClientError.Transaction.TransactionTimedOut",
                    "Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration",
                }:
                    logger.warning(
                        "Cypher query exceeded its execution timeout",
                        event_type="query_execution_timeout",
                        component="Neo4jClient.execute_query",
                        query=query,
                        timeout_seconds=self.cfg.neo4j_query_timeout,
                        error_code=e.code,
                    )
                    return (
                        "Query execution timed out after "
                        f"{self.cfg.neo4j_query_timeout:g} seconds. Please consider optimizing your query."
                    )

                logger.error(
                    "Neo4j error during query execution",
                    event_type="query_execution_error",
                    component="Neo4jClient.execute_query",
                    query=query,
                    error_code=e.code,
                    error_message=str(e),
                )
                return f"Neo4j query error: {str(e)}"

            except Exception as e:
                logger.error(
                    "Unexpected error during query execution",
                    event_type="query_execution_error",
                    component="Neo4jClient.execute_query",
                    query=query,
                    error_type=type(e).__name__,
                    error_message=str(e)
                )
                return f"An error occurred while executing the query: {str(e)}"

    @staticmethod
    def escape_lucene_query(search_term: str) -> str:
        """
        Escape characters that have special meaning in the Lucene query parser.

        Entity names may legitimately contain characters such as parentheses,
        brackets, braces, slashes, hyphens, or carets. They must be escaped
        rather than removed so that the original entity text is preserved.
        """
        lucene_special_pattern = re.compile(
            r'(&&|\|\||[+\-!(){}\[\]^"~*?:\\/])'
        )
        return lucene_special_pattern.sub(r'\\\1', search_term)

    @log_execution_time(logger, component="Neo4jClient.fulltext_search")
    def fulltext_search(self, node_label: str, search_term: str, top_k: int = 10, add_idx: bool = True) -> list[Any] | str:
        
        # ------------------------------------
        #  MAYBE WE CAN ALSO RETURN NODE IDS
        # ------------------------------------

        logger.debug(
            "Performing Fulltext search query",
            event_type="fulltext_search_started",
            component="Neo4jClient.fulltext_search",
            node_label=node_label,
            search_term=search_term,
            top_k=top_k,
            add_idx=add_idx
        )
        
        index_name = self.fulltext_index_mappings.get_index_name_by_node_type(
            node_label
        )
        property_name = self.fulltext_index_mappings.get_property_name_by_node_type(
            node_label
        )

        escaped_search_term = self.escape_lucene_query(search_term)

        query = f"""
        CALL db.index.fulltext.queryNodes($index_name, $search_term)
        YIELD node, score
        RETURN node.{property_name} AS name, ROUND(score, 3) AS score
        ORDER BY score DESC
        """

        parameters = {
            "index_name": index_name,
            "search_term": escaped_search_term,
        }
        if add_idx:
            records = self.execute_query(
                query,
                top_k=top_k,
                parameters=parameters,
            )
            if not records or isinstance(records, str):
                logger.warning(
                    "Fulltext search returned no records or an error",
                    event_type="fulltext_search_no_results",
                    component="Neo4jClient.fulltext_search",
                    node_label=node_label,
                    search_term=search_term,
                    results=records
                )
                return records

            result = []
            for idx, record in enumerate(records, start=1):
                result.append({"rank": idx} | record)

            return result
        
        execution_result = self.execute_query(
            query,
            top_k=top_k,
            parameters=parameters,
        )

        logger.info(
            "Fulltext search completed successfully",
            event_type="fulltext_search_completed",
            component="Neo4jClient.fulltext_search",
            node_label=node_label,
            search_term=search_term,
            ranked=add_idx,
            result_count=len(execution_result) if isinstance(execution_result, list) else 0
        )

        return execution_result

    def list_vector_indexes(self) -> list[str]:
        with self.driver.session(
            database=self.cfg.neo4j_db_name,
            default_access_mode=neo4j.READ_ACCESS
        ) as session:
            query = """
            SHOW VECTOR INDEXES YIELD name 
            RETURN name
            """
            records = session.run(query)

            indexes = [res.data()["name"] for res in records]

        logger.info(
            "Retrieved list of vector indexes",
            event_type="vector_index_list_retrieved",
            component="Neo4jClient.list_vector_indexes",
            index_count=len(indexes),
            indexes=indexes
        )

        return indexes
    
    # In case I decide to use it as a context manager in the future
    def __enter__(self) -> Self:
        return self
    
    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        self.close_driver()
        return False
