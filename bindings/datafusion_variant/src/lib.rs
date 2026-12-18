use datafusion::arrow::{
    array::AsArray,
    datatypes::{DataType, Int64Type, UInt64Type},
    record_batch::RecordBatch,
};
use datafusion::prelude::{ParquetReadOptions, SessionConfig, SessionContext};
use parquet_variant_compute::VariantType;
use pyo3::exceptions::{PyRuntimeError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyModule, PyTuple};
use tokio::runtime::{Builder, Runtime};

fn runtime_error(err: impl std::fmt::Display) -> PyErr {
    PyRuntimeError::new_err(err.to_string())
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
            runtime.block_on(async {
                for (index, path) in files.into_iter().enumerate() {
                    let name = format!("event_file_{index}");
                    context
                        .register_parquet(name.as_str(), &path, ParquetReadOptions::default())
                        .await
                        .map_err(runtime_error)?;
                    let provider = context
                        .table_provider(name.as_str())
                        .await
                        .map_err(runtime_error)?;
                    let schema = provider.schema();
                    if !schema
                        .field_with_name("data")
                        .is_ok_and(|field| field.has_valid_extension_type::<VariantType>())
                    {
                        return Err(PyValueError::new_err(format!(
                            "{path}: data must be a Parquet Variant column"
                        )));
                    }
                }
                Ok::<_, PyErr>(())
            })?;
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
