""" Mortal Engine for 4p game"""
from contextlib import nullcontext
import torch
import numpy as np
from torch.distributions import Normal, Categorical
from bot.local.belief_engine import select_inference_device
from bot.local.model import Brain, DQN

class MortalEngine:
    """ Mortal Engine for local Bot 4p"""
    def __init__(
        self,
        brain,
        dqn,
        is_oracle,
        version,
        device = None,
        stochastic_latent = False,
        enable_amp = False,
        enable_quick_eval = True,
        enable_rule_based_agari_guard = False,
        name = 'NoName',
        boltzmann_epsilon = 0,
        boltzmann_temp = 1,
        top_p = 1,
    ):
        self.engine_type = 'mortal'
        self.device = device or torch.device('cpu')
        assert isinstance(self.device, torch.device)
        self.brain = brain.to(self.device).eval()
        self.dqn = dqn.to(self.device).eval()
        self.is_oracle = is_oracle
        self.version = version
        self.stochastic_latent = stochastic_latent

        self.enable_amp = enable_amp
        self.enable_quick_eval = enable_quick_eval
        self.enable_rule_based_agari_guard = enable_rule_based_agari_guard
        self.name = name

        self.boltzmann_epsilon = boltzmann_epsilon
        self.boltzmann_temp = boltzmann_temp
        self.top_p = top_p

    def react_batch(self, obs, masks, invisible_obs):
        # 仅在显式开启 AMP 时进入 torch.autocast，规避 MPS/CPU 兼容性问题
        amp_ctx = torch.autocast(self.device.type) if self.enable_amp else nullcontext()
        with amp_ctx, torch.no_grad():
            return self._react_batch(obs, masks, invisible_obs)

    def _react_batch(self, obs, masks, invisible_obs):
        obs = torch.as_tensor(np.stack(obs, axis=0), device=self.device)
        masks = torch.as_tensor(np.stack(masks, axis=0), device=self.device)
        invisible_obs = None
        if self.is_oracle:
            invisible_obs = torch.as_tensor(np.stack(invisible_obs, axis=0), device=self.device)
        batch_size = obs.shape[0]

        match self.version:
            case 1:
                mu, logsig = self.brain(obs, invisible_obs)
                if self.stochastic_latent:
                    latent = Normal(mu, logsig.exp() + 1e-6).sample()
                else:
                    latent = mu
                q_out = self.dqn(latent, masks)
            case 2 | 3 | 4:
                phi = self.brain(obs)
                q_out = self.dqn(phi, masks)

        if self.boltzmann_epsilon > 0:
            is_greedy = torch.full((batch_size,), 1-self.boltzmann_epsilon, device=self.device).bernoulli().to(torch.bool)
            logits = (q_out / self.boltzmann_temp).masked_fill(~masks, -torch.inf)
            sampled = sample_top_p(logits, self.top_p)
            actions = torch.where(is_greedy, q_out.argmax(-1), sampled)
        else:
            is_greedy = torch.ones(batch_size, dtype=torch.bool, device=self.device)
            actions = q_out.argmax(-1)

        return actions.tolist(), q_out.tolist(), masks.tolist(), is_greedy.tolist()

def sample_top_p(logits, p):
    if p >= 1:
        return Categorical(logits=logits).sample()
    if p <= 0:
        return logits.argmax(-1)
    probs = logits.softmax(-1)
    probs_sort, probs_idx = probs.sort(-1, descending=True)
    probs_sum = probs_sort.cumsum(-1)
    mask = probs_sum - probs_sort > p
    probs_sort[mask] = 0.
    sampled = probs_idx.gather(-1, probs_sort.multinomial(1)).squeeze(-1)
    return sampled

class EnsembleMortalEngine:
    """多模型 Q 值等权平均集成引擎（支持 ZC211 M00 3-Seed 打包权重）"""
    def __init__(
        self,
        members,
        version,
        device=None,
        enable_amp=False,
        enable_quick_eval=False,
        enable_rule_based_agari_guard=False,
        name='zc211_m00_ensemble',
        boltzmann_epsilon=0,
        boltzmann_temp=1,
        top_p=1,
    ):
        self.engine_type = 'mortal'
        self.device = device or torch.device('cpu')
        assert isinstance(self.device, torch.device)
        self.members = [
            (brain.to(self.device).eval(), dqn.to(self.device).eval())
            for brain, dqn in members
        ]
        self.is_oracle = False
        self.version = version
        self.stochastic_latent = False
        self.enable_amp = enable_amp
        self.enable_quick_eval = enable_quick_eval
        self.enable_rule_based_agari_guard = enable_rule_based_agari_guard
        self.name = name
        self.boltzmann_epsilon = boltzmann_epsilon
        self.boltzmann_temp = boltzmann_temp
        self.top_p = top_p

    def react_batch(self, obs, masks, invisible_obs):
        # 仅在显式开启 AMP 时进入 torch.autocast，规避 MPS/CPU 兼容性问题
        amp_ctx = torch.autocast(self.device.type) if self.enable_amp else nullcontext()
        with amp_ctx, torch.no_grad():
            obs_t = torch.as_tensor(np.stack(obs, axis=0), device=self.device)
            masks_t = torch.as_tensor(np.stack(masks, axis=0), device=self.device)
            batch_size = obs_t.shape[0]
            q_sum = None
            for brain, dqn in self.members:
                phi = brain(obs_t)
                q_i = dqn(phi, masks_t)
                q_sum = q_i if q_sum is None else (q_sum + q_i)
            q_out = q_sum / float(len(self.members))

            if self.boltzmann_epsilon > 0:
                is_greedy = torch.full(
                    (batch_size,), 1 - self.boltzmann_epsilon, device=self.device
                ).bernoulli().to(torch.bool)
                logits = (q_out / self.boltzmann_temp).masked_fill(~masks_t, -torch.inf)
                sampled = sample_top_p(logits, self.top_p)
                actions = torch.where(is_greedy, q_out.argmax(-1), sampled)
            else:
                is_greedy = torch.ones(batch_size, dtype=torch.bool, device=self.device)
                actions = q_out.argmax(-1)
            return actions.tolist(), q_out.tolist(), masks_t.tolist(), is_greedy.tolist()


def _build_brain_dqn(state: dict):
    cfg = state.get('config') or {}
    version = cfg.get('control', {}).get('version', 4)
    resnet = cfg.get('resnet', {})
    conv_channels = resnet.get('conv_channels', 192)
    num_blocks = resnet.get('num_blocks', 40)
    mortal = Brain(version=version, conv_channels=conv_channels, num_blocks=num_blocks).eval()
    dqn = DQN(version=version).eval()
    mortal.load_state_dict(state['mortal'])
    dqn.load_state_dict(state['current_dqn'])
    return mortal, dqn, version


def get_engine(model_file:str) -> MortalEngine:
    """ Create and return Mortal engine object
    params:
        model_file(str): Mortal model file path"""
    device = select_inference_device()

    state = torch.load(model_file, map_location='cpu', weights_only=False)

    if state.get('ensemble_format') == 'zc211_q_avg_v1':
        raw_members = state.get('members') or []
        if not raw_members:
            raise ValueError(f"Ensemble checkpoint {model_file} contains no members")
        members = []
        version = 4
        for member_state in raw_members:
            mortal, dqn, version = _build_brain_dqn(member_state)
            members.append((mortal, dqn))
        return EnsembleMortalEngine(
            members=members,
            version=version,
            device=device,
            enable_amp=False,
            enable_quick_eval=False,
            enable_rule_based_agari_guard=False,
            name=state.get('name', 'zc211_m00_ensemble'),
        )

    mortal, dqn, version = _build_brain_dqn(state)

    engine = MortalEngine(
        mortal,
        dqn,
        is_oracle = False,
        device = device,
        enable_amp = False,
        enable_quick_eval = False,
        enable_rule_based_agari_guard = False,
        name = 'mortal',
        version = version,
    )

    return engine