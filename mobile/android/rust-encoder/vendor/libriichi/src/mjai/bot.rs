use super::EventWithCanAct;
use super::{Event, EventExt};
#[cfg(feature = "pymod")]
use crate::agent::{BatchAgent, MortalBatchAgent};
use crate::state::PlayerState;

use anyhow::{Context, Result};
#[cfg(feature = "pymod")]
use pyo3::prelude::*;
use serde_json as json;

#[cfg(feature = "pymod")]
#[pyclass]
pub struct Bot {
    agent: MortalBatchAgent,
    // pyo3 0.25 dropped `&T: IntoPyObject`, so the previous `#[getter] fn state(&self)
    // -> &PlayerState` no longer compiles; expose the field instead (GameState does the same).
    #[pyo3(get)]
    state: PlayerState,
    log: Vec<EventExt>,
}

#[cfg(feature = "pymod")]
#[pymethods]
impl Bot {
    #[new]
    fn new(engine: PyObject, player_id: u8) -> Result<Self> {
        let agent = MortalBatchAgent::new(engine, &[player_id])?;
        let state = PlayerState::new(player_id);
        Ok(Self {
            agent,
            state,
            log: vec![],
        })
    }

    fn name(&self) -> String {
        self.agent.name()
    }

    fn react(&mut self, event_json: &str) -> Result<Option<String>> {
        let event = json::from_str(event_json)?;
        self.state.update(&event)?;
        self.log.push(EventExt::no_meta(event));

        if !self.state.last_cans().can_act() {
            return Ok(None);
        }

        self.agent.set_scene(0, &self.log, &self.state, None)?;
        let reaction = self
            .agent
            .get_reaction(0, &self.log, &self.state, None)
            .context("failed to get reaction")?;

        let ret = json::to_string(&reaction)?;
        Ok(Some(ret))
    }
}

#[cfg(not(feature = "pymod"))]
pub struct Bot {
    state: PlayerState,
    log: Vec<EventExt>,
}

#[cfg(not(feature = "pymod"))]
impl Bot {
    pub fn new_stub(player_id: u8) -> Result<Self> {
        let state = PlayerState::new(player_id);
        Ok(Self {
            state,
            log: vec![],
        })
    }
}
