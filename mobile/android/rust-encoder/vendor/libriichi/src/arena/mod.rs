mod board;
mod game;
#[cfg(any(feature = "pymod", feature = "native_arena"))]
mod one_vs_three;
mod result;
#[cfg(feature = "pymod")]
mod two_vs_two;

pub use board::Board;
#[cfg(feature = "wasm")]
pub use board::{AgentContext, BoardState, Poll};
pub use result::GameResult;

use crate::py_helper::add_submodule;
#[cfg(any(feature = "pymod", feature = "native_arena"))]
pub use one_vs_three::OneVsThree;
#[cfg(feature = "pymod")]
use two_vs_two::TwoVsTwo;

#[cfg(feature = "pymod")]
use pyo3::prelude::*;

#[cfg(feature = "pymod")]
pub(crate) fn register_module(
    py: Python<'_>,
    prefix: &str,
    super_mod: &Bound<'_, PyModule>,
) -> PyResult<()> {
    let m = PyModule::new(py, "arena")?;
    m.add_class::<OneVsThree>()?;
    m.add_class::<TwoVsTwo>()?;
    add_submodule(py, prefix, super_mod, &m)
}
