// Labels for the `search_type` of a chat record. The first three are what the
// current app records; the rest come from records of the previous app.
const SEARCH_TYPES = {
  db_search: { label: 'Graph question', color: 'primary' },
  vector_search: { label: 'Vector search', color: 'secondary' },
  resume: { label: 'Review approval', color: 'default' },
  generate_and_execute: { label: 'Generate & Execute', color: 'primary' },
  query_execution: { label: 'Execute Only', color: 'secondary' },
  query_execution_with_retry: { label: 'Execute Only', color: 'secondary' },
};

export function searchTypeInfo(searchType) {
  return SEARCH_TYPES[searchType] || { label: searchType || '-', color: 'default' };
}

export function searchTypeLabel(searchType) {
  return searchTypeInfo(searchType).label;
}
