#pragma once

#include "quartz/tasograph/tasograph.h"

#include <cstdint>
#include <stdexcept>
#include <vector>

#if __has_include(<lz4.h>)
#include <lz4.h>
#else
// The benchmark machine has the LZ4 v1 runtime but no development headers.
// Use only these three stable block API functions.
extern "C" {
int LZ4_compressBound(int);
int LZ4_compress_default(const char *, char *, int, int);
int LZ4_decompress_safe(const char *, char *, int, int);
}
#endif

namespace quartz {

// In-memory queue storage for large S248 inputs. A QASM round trip would
// renumber operations and could change which node a fixed seed selects.
// A snapshot belongs to the search Context and never leaves the process.
class PackedCandidate {
 public:
  explicit PackedCandidate(const Graph &g)
      : context_(g.context), guid_(g.special_op_guid),
        countdown_(g.roqc_countdown), reduction_(g.roqc_gates_reduction) {
    if (g.pre_roqc_graph) {
      throw std::logic_error("Cannot pack a graph with step history");
    }
    std::vector<uint64_t> words;
    words.reserve(22 * g.inEdges.size() + 128);
    auto op = [&](const Op &n) {
      words.push_back(n.guid);
      words.push_back(n.ptr ? uint64_t(n.ptr->tp) + 1 : 0);
    };
    auto pair = [&](int hi, int lo) {
      words.push_back((uint64_t(uint32_t(hi)) << 32) | uint32_t(lo));
    };
    // Preserve empty edge lists as well as all source/destination indices.
    auto nodes = [&](const auto &adj, bool incoming) {
      words.push_back(adj.size());
      for (const auto &[node, edges] : adj) {
        op(node);
        words.push_back(edges.size());
        for (const auto &e : edges) {
          op(incoming ? e.srcOp : e.dstOp);
          pair(e.srcIdx, e.dstIdx);
        }
      }
    };
    nodes(g.inEdges, true);
    nodes(g.outEdges, false);
    words.push_back(g.input_qubit_op_2_qubit_idx.size());
    for (const auto &[node, index] : g.input_qubit_op_2_qubit_idx) {
      op(node);
      pair(index, 0);
    }
    words.push_back(g.pos_2_logical_qubit.size());
    for (const auto &[pos, index] : g.pos_2_logical_qubit) {
      op(pos.op);
      pair(index, pos.idx);
    }
    words.push_back(g.param_idx.size());
    for (const auto &[node, index] : g.param_idx) {
      op(node);
      pair(index, 0);
    }
    if (words.size() > (1u << 27)) {
      throw std::length_error("Candidate exceeds the LZ4 block size limit");
    }
    size_ = static_cast<int>(words.size() * sizeof(uint64_t));
    std::vector<char> tmp(LZ4_compressBound(size_));
    int n =
        LZ4_compress_default(reinterpret_cast<const char *>(words.data()),
                             tmp.data(), size_, static_cast<int>(tmp.size()));
    if (n <= 0) {
      throw std::runtime_error("Failed to compress candidate");
    }
    bytes_.assign(tmp.begin(), tmp.begin() + n);
  }

  std::shared_ptr<Graph> restore() const {
    std::vector<uint64_t> words(size_ / sizeof(uint64_t));
    if (LZ4_decompress_safe(bytes_.data(),
                            reinterpret_cast<char *>(words.data()),
                            static_cast<int>(bytes_.size()), size_) != size_) {
      throw std::runtime_error("Failed to decompress candidate");
    }
    auto g = std::make_shared<Graph>(context_);
    g->special_op_guid = guid_;
    g->roqc_countdown = countdown_;
    g->roqc_gates_reduction = reduction_;
    size_t i = 0;
    auto next = [&]() { return words.at(i++); };
    auto op = [&]() {
      auto id = next();
      auto type = next();
      return Op(id, type ? context_->get_gate(static_cast<GateType>(type - 1))
                         : nullptr);
    };
    auto hi = [](uint64_t v) { return int32_t(v >> 32); };
    auto lo = [](uint64_t v) { return int32_t(v); };
    auto nodes = [&](auto &adj, bool incoming) {
      for (size_t j = next(); j; --j) {
        auto node = op();
        auto &edges = adj.try_emplace(adj.end(), node)->second;
        for (size_t k = next(); k; --k) {
          auto other = op();
          auto idx = next();
          edges.emplace_hint(edges.end(), incoming ? other : node,
                             incoming ? node : other, hi(idx), lo(idx));
        }
      }
    };
    nodes(g->inEdges, true);
    nodes(g->outEdges, false);
    for (size_t j = next(); j; --j) {
      auto node = op();
      g->input_qubit_op_2_qubit_idx.emplace(node, hi(next()));
    }
    for (size_t j = next(); j; --j) {
      auto node = op();
      auto idx = next();
      g->pos_2_logical_qubit.emplace(Pos(node, lo(idx)), hi(idx));
    }
    for (size_t j = next(); j; --j) {
      auto node = op();
      g->param_idx.emplace(node, hi(next()));
    }
    if (i != words.size()) {
      throw std::runtime_error("Invalid candidate length");
    }
    return g;
  }

 private:
  Context *context_;
  size_t guid_, countdown_;
  float reduction_;
  int size_;
  std::vector<char> bytes_;
};

}  // namespace quartz
