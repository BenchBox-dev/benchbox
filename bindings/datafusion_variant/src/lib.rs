use std::sync::Arc;

use datafusion::arrow::{
    array::AsArray,
    datatypes::{DataType, Int64Type, UInt64Type},
    record_batch::RecordBatch,
};
use datafusion::datasource::listing::{ListingTable, ListingTableConfig, ListingTableUrl};
use datafusion::execution::options::ReadOptions;
use datafusion::object_store::ObjectStoreExt;
use datafusion::prelude::{ParquetReadOptions, SessionConfig, SessionContext};
use datafusion_variant::VariantExprAdapterFactory;
use parquet_variant_compute::VariantType;
use pyo3::exceptions::{PyRuntimeError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyModule, PyTuple};
use tokio::runtime::{Builder, Runtime};

fn runtime_error(err: impl std::fmt::Display) -> PyErr {
    PyRuntimeError::new_err(err.to_string())
}

async fn register_events(context: &SessionContext, files: &[String]) -> PyResult<()> {
    let state = context.state();
    let options = ParquetReadOptions::default()
        .to_listing_options(&context.copied_config(), context.copied_table_options());
    let urls = files
        .iter()
        .map(ListingTableUrl::parse)
        .collect::<Result<Vec<_>, _>>()
        .map_err(runtime_error)?;
    let first = urls
        .first()
        .ok_or_else(|| PyValueError::new_err("files must not be empty"))?;
    let store = state
        .runtime_env()
        .object_store(first)
        .map_err(runtime_error)?;
    let mut objects = Vec::with_capacity(urls.len());
    for (path, url) in files.iter().zip(&urls) {
        let object = store.head(url.prefix()).await.map_err(runtime_error)?;
        let schema = options
            .format
            .infer_schema(&state, &store, std::slice::from_ref(&object))
            .await
            .map_err(runtime_error)?;
        if !schema
            .field_with_name("data")
            .is_ok_and(|field| field.has_valid_extension_type::<VariantType>())
        {
            return Err(PyValueError::new_err(format!(
                "{path}: data must be a Parquet Variant column"
            )));
        }
        objects.push(object);
    }
    let schema = options
        .format
        .infer_schema(&state, &store, &objects)
        .await
        .map_err(runtime_error)?;
    let config = ListingTableConfig::new_with_multi_paths(urls)
        .with_listing_options(options)
        .with_schema(schema);
    let table = ListingTable::try_new(config)
        .map_err(runtime_error)?
        .with_cache(
            context
                .runtime_env()
                .cache_manager
                .get_file_statistic_cache(),
        )
        .with_expr_adapter_factory(Arc::new(VariantExprAdapterFactory::default()));
    context
        .register_table("event_file_0", Arc::new(table))
        .map_err(runtime_error)?;
    Ok(())
}

#[pyclass]
struct Session {
    context: SessionContext,
    runtime: Runtime,
}

#[pymethods]
impl Session {
    #[new]
    fn new(py: Python<'_>, files: Vec<String>, threads: usize) -> PyResult<Self> {
        if threads == 0 {
            return Err(PyValueError::new_err("threads must be positive"));
        }
        py.detach(|| {
            let runtime = Builder::new_multi_thread()
                .worker_threads(threads)
                .enable_all()
                .build()
                .map_err(runtime_error)?;
            let mut context = SessionContext::new_with_config(
                SessionConfig::new().with_target_partitions(threads),
            );
            datafusion_variant::register_all(&mut context).map_err(runtime_error)?;
            runtime.block_on(register_events(&context, &files))?;
            Ok(Self { context, runtime })
        })
    }

    fn query(&self, py: Python<'_>, sql: &str) -> PyResult<Vec<Py<PyTuple>>> {
        let batches = py
            .detach(|| {
                self.runtime
                    .block_on(async { self.context.sql(sql).await?.collect().await })
            })
            .map_err(runtime_error)?;
        rows(py, batches)
    }
}

fn rows(py: Python<'_>, batches: Vec<RecordBatch>) -> PyResult<Vec<Py<PyTuple>>> {
    let mut rows = Vec::new();
    for batch in batches {
        for index in 0..batch.num_rows() {
            let values = batch
                .columns()
                .iter()
                .map(|column| {
                    use pyo3::IntoPyObjectExt;
                    if column.is_null(index) {
                        return Ok(py.None());
                    }
                    match column.data_type() {
                        DataType::Int64 => column
                            .as_primitive::<Int64Type>()
                            .value(index)
                            .into_py_any(py),
                        DataType::UInt64 => column
                            .as_primitive::<UInt64Type>()
                            .value(index)
                            .into_py_any(py),
                        DataType::Utf8 => column.as_string::<i32>().value(index).into_py_any(py),
                        DataType::LargeUtf8 => {
                            column.as_string::<i64>().value(index).into_py_any(py)
                        }
                        DataType::Utf8View => column.as_string_view().value(index).into_py_any(py),
                        data_type => Err(PyTypeError::new_err(format!(
                            "unsupported query result type: {data_type}"
                        ))),
                    }
                })
                .collect::<PyResult<Vec<_>>>()?;
            rows.push(PyTuple::new(py, values)?.unbind());
        }
    }
    Ok(rows)
}

#[pymodule]
fn benchbox_datafusion_variant(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("DATAFUSION_VERSION", datafusion::DATAFUSION_VERSION)?;
    module.add_class::<Session>()
}
