"""BTD6AI PR #1 learner. Uses final replay returns as targets. See NOTICE.md."""
import os
from collections import deque

import numpy as np


class MLP:
    def __init__(self, sizes, rng):
        self.W, self.b = [], []
        for i in range(len(sizes) - 1):
            scale = np.sqrt(2.0 / sizes[i])
            if i == len(sizes) - 2:
                scale *= 0.1
            self.W.append((rng.standard_normal((sizes[i], sizes[i + 1])) * scale).astype(np.float32))
            self.b.append(np.zeros(sizes[i + 1], dtype=np.float32))

    def forward(self, x, keep=False):
        acts = [x]
        h = x
        last = len(self.W) - 1
        for i, (W, b) in enumerate(zip(self.W, self.b)):
            z = h @ W + b
            h = z if i == last else np.maximum(z, 0.0)
            acts.append(h)
        return (h, acts) if keep else h

    def backward(self, acts, dout):
        L = len(self.W)
        gW, gb = [None] * L, [None] * L
        d = dout
        for i in reversed(range(L)):
            gW[i] = acts[i].T @ d
            gb[i] = d.sum(axis=0)
            if i > 0:
                d = (d @ self.W[i].T) * (acts[i] > 0)
        return gW, gb

    def params(self):
        return self.W + self.b

    def copy_from(self, other, tau=1.0):
        for p, q in zip(self.params(), other.params()):
            p *= (1.0 - tau)
            p += tau * q


class Adam:
    def __init__(self, params, lr, b1=0.9, b2=0.999, eps=1e-8):
        self.lr, self.b1, self.b2, self.eps = lr, b1, b2, eps
        self.m = [np.zeros_like(p) for p in params]
        self.v = [np.zeros_like(p) for p in params]
        self.t = 0

    def step(self, params, grads):
        self.t += 1
        c1 = 1 - self.b1 ** self.t
        c2 = 1 - self.b2 ** self.t
        for p, g, m, v in zip(params, grads, self.m, self.v):
            m *= self.b1
            m += (1 - self.b1) * g
            v *= self.b2
            v += (1 - self.b2) * g * g
            p -= self.lr * (m / c1) / (np.sqrt(v / c2) + self.eps)


class Replay:
    def __init__(self, capacity, obs_dim, n_actions):
        self.cap = capacity
        self.s = np.zeros((capacity, obs_dim), np.float32)
        self.a = np.zeros(capacity, np.int32)
        self.r = np.zeros(capacity, np.float32)
        self.s2 = np.zeros((capacity, obs_dim), np.float32)
        self.m2 = np.zeros((capacity, n_actions), bool)
        self.d = np.zeros(capacity, np.float32)
        self.g = np.ones(capacity, np.float32)
        self.n = 0
        self.i = 0

    def add(self, s, a, r, s2, m2, d, g=1.0):
        j = self.i
        self.s[j], self.a[j], self.r[j], self.s2[j], self.m2[j], self.d[j], self.g[j] = s, a, r, s2, m2, d, g
        self.i = (self.i + 1) % self.cap
        self.n = min(self.n + 1, self.cap)

    def sample(self, rng, batch):
        idx = rng.integers(0, self.n, size=batch)
        return self.s[idx], self.a[idx], self.r[idx], self.s2[idx], self.m2[idx], self.d[idx], self.g[idx]

    def save(self, path):
        tmp = path + ".tmp.npz"
        np.savez(tmp, s=self.s[: self.n], a=self.a[: self.n], r=self.r[: self.n],
                 s2=self.s2[: self.n], m2=self.m2[: self.n], d=self.d[: self.n], g=self.g[: self.n], i=self.i, n=self.n)
        os.replace(tmp, path)

    def load(self, path):
        z = np.load(path)
        n = min(int(z["n"]), self.cap)
        self.s[:n], self.a[:n], self.r[:n] = z["s"][:n], z["a"][:n], z["r"][:n]
        self.s2[:n], self.m2[:n], self.d[:n], self.g[:n] = z["s2"][:n], z["m2"][:n], z["d"][:n], z["g"][:n]
        self.n = n
        self.i = n % self.cap


class DQNAgent:
    slot_block = None         # (first action, tower types, slots) of the 'buy tower t on slot s' actions, when the net picks slots

    def __init__(self, obs_dim, n_actions, acfg, rng):
        self.obs_dim, self.n_actions, self.cfg, self.rng = obs_dim, n_actions, acfg, rng
        sizes = [obs_dim] + list(acfg["hidden"]) + [n_actions]
        self.net = MLP(sizes, rng)
        self.target = MLP(sizes, rng)
        self.target.copy_from(self.net)
        self.opt = Adam(self.net.params(), acfg["lr"])
        self.replay = Replay(acfg["replay_size"], obs_dim, n_actions)
        self.episodes = 0
        self.updates = 0
        self.env_steps = 0
        self.nstep = int(acfg.get("n_step", 8))
        self._buf = deque()
        self._ep_i = 0            # replay slot of the first transition of the current episode
        self._ep_steps = 0        # env steps remembered in the current episode
        self.slot_block = None    # (first action, tower types, slots) of the 'buy tower t on slot s' actions, when the net picks slots
        self.eps_origin = 0       # exploration is counted from this episode (a foundation load restarts the schedule)
        self.visits = None        # per-action tries on THIS map, shared with the env for the curiosity bonus

    def learn(self):
        c = self.cfg
        if self.replay.n < max(c["batch"], c["learn_start"]):
            return None
        # Fired before the weights move, so a chart can show the builds this update is about to learn from.
        hook = getattr(self, "before_update", None)
        if hook is not None:
            try:
                hook(int(self.updates))
            except Exception:
                pass
        s, a, r, _s2, _m2, _d, _g = self.replay.sample(self.rng, c["batch"])
        B = len(a)
        # The stored return is the whole target. A click is worth the return already stored
        # for it: the rounds survived, the lives gained or lost, and the win or loss.
        y = np.asarray(r, dtype=np.float64).copy()
        self.last_y = y
        out, acts = self.net.forward(s, keep=True)
        q = out[np.arange(B), a]
        td = q - y
        loss = float(np.where(np.abs(td) < 1, 0.5 * td * td, np.abs(td) - 0.5).mean())  # Huber
        dout = np.zeros_like(out)
        dout[np.arange(B), a] = np.clip(td, -1.0, 1.0) / B
        gW, gb = self.net.backward(acts, dout)
        grads = gW + gb
        norm = float(np.sqrt(sum(float((g * g).sum()) for g in grads)))
        if norm > c["grad_clip"]:
            grads = [g * (c["grad_clip"] / norm) for g in grads]
        self.opt.step(self.net.params(), grads)
        self.target.copy_from(self.net, tau=c["tau"])
        self.updates += 1
        return loss

    # ---------------------------------------------------------------- persistence
    def save(self, model_path, replay_path):
        d = {"episodes": self.episodes, "updates": self.updates, "env_steps": self.env_steps,
             "adam_t": self.opt.t, "eps_origin": int(getattr(self, "eps_origin", 0) or 0)}
        for i, p in enumerate(self.net.params()):
            d[f"net{i}"] = p
        for i, p in enumerate(self.target.params()):
            d[f"tgt{i}"] = p
        for i, p in enumerate(self.opt.m):
            d[f"m{i}"] = p
        for i, p in enumerate(self.opt.v):
            d[f"v{i}"] = p
        tmp = model_path + ".tmp.npz"
        np.savez(tmp, **d)
        os.replace(tmp, model_path)
        self.replay.save(replay_path)

    def load(self, model_path, replay_path=None):
        z = np.load(model_path)
        for i, p in enumerate(self.net.params()):
            p[...] = z[f"net{i}"]
        for i, p in enumerate(self.target.params()):
            p[...] = z[f"tgt{i}"]
        for i, p in enumerate(self.opt.m):
            p[...] = z[f"m{i}"]
        for i, p in enumerate(self.opt.v):
            p[...] = z[f"v{i}"]
        self.opt.t = int(z["adam_t"])
        self.episodes = int(z["episodes"])
        self.updates = int(z["updates"])
        self.env_steps = int(z["env_steps"])
        self.eps_origin = int(z["eps_origin"]) if "eps_origin" in z.files else 0
        if replay_path and os.path.exists(replay_path):
            self.replay.load(replay_path)


