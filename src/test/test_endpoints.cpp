// Endpoint ablation: one opening shared by all seeds, one fixed-k search
// per seed, then one closing on the best graph (including intermediate steps).
#include "quartz/tasograph/substitution.h"
#include "quartz/tasograph/tasograph.h"

#ifdef QALM_ENDPOINT_LZ4
#include "endpoint_queue.h"
#endif

#include <charconv>
#include <chrono>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <stdexcept>
#include <string_view>

using namespace quartz;

namespace {
using Clock = std::chrono::steady_clock;
using Circuit = std::shared_ptr<Graph>;

double elapsed(Clock::time_point start) {
  return std::chrono::duration<double>(Clock::now() - start).count();
}

unsigned number(std::string_view text) {
  unsigned n;
  const char *end = text.data() + text.size();
  auto result = std::from_chars(text.data(), end, n);
  if (result.ec != std::errc{} || result.ptr != end) {
    throw std::invalid_argument("Expected an unsigned integer");
  }
  return n;
}

Circuit load(Context &ctx, const char *file) {
  auto g = Graph::from_qasm_file(&ctx, file);
  if (!g) {
    throw std::runtime_error("Cannot read circuit: " + std::string(file));
  }
  return g;
}

void save(const Circuit &graph, const std::string &file) {
  std::ofstream stream;
  stream.exceptions(std::ios::failbit | std::ios::badbit);
  stream.open(file);
  stream << graph->to_qasm();
  stream.close();
}

// A single call can perform several passes. Do not iterate to a fixed point
// or accept a different graph on a tie at either boundary.
Circuit simplify(const Circuit &input) {
  auto result = input->roqc_checked(false);
  if (!result) {
    throw std::runtime_error("ROQC failed at a search boundary");
  }
  return result->gate_count() < input->gate_count() ? result : input;
}

void open_circuit(Context &ctx, const char *input, const char *output) {
  auto original = load(ctx, input);
  const auto start = Clock::now();
  auto opening = simplify(original);
  const auto seconds = elapsed(start);
  save(opening, output);
  std::cerr << "RESULT orig=" << original->gate_count()
            << " orig_cx=" << original->specific_gate_count(GateType::cx)
            << " start=" << opening->gate_count()
            << " start_cx=" << opening->specific_gate_count(GateType::cx)
            << " opening_s=" << seconds << '\n';
}

void search(Context &ctx, const char *input, const std::string &output,
            const char *rules_file, std::string_view suite, unsigned seed,
            unsigned seconds, unsigned max_rounds) {
  if (!seconds || (suite != "S26" && suite != "S248")) {
    throw std::invalid_argument("Expected S26 or S248 and a positive budget");
  }
  EquivalenceSet eqs;
  if (!eqs.load_json(&ctx, rules_file, false)) {
    throw std::runtime_error("Cannot load the Nam (5,3) rules");
  }
  auto rules = GraphXfer::get_all_xfers_from_eqs(&ctx, eqs);
  if (rules.size() != 1453) {
    throw std::runtime_error("Expected 1,453 directed Nam (5,3) rules");
  }
  auto opening = load(ctx, input);
  const int initial = opening->gate_count();
  const bool packed = suite == "S248" && initial >= 850;
  QalmSearchStats stats;
  QalmSearchOptions options;
  options.roqc_after_branch = false;
  options.max_rounds = max_rounds;
  options.stats = &stats;
  if (packed) {
#ifdef QALM_ENDPOINT_LZ4
    options.pack = [](const Graph &g) {
      auto snapshot = std::make_shared<PackedCandidate>(g);
      return [snapshot]() { return snapshot->restore(); };
    };
#else
    throw std::runtime_error(
        "Large S248 inputs need liblz4. Install it and rebuild.");
#endif
  }

  // Retain pointers only during search. Writing or simplifying a checkpoint
  // inside the loop would change the timed experiment.
  std::map<unsigned, Circuit> checkpoints;
  for (unsigned t : {30u, 60u, 300u, 600u, 1200u, 1800u, 2700u, 3600u}) {
    if (t < seconds) {
      checkpoints[t] = opening;
    }
  }
  checkpoints[seconds] = opening;
  const auto start = Clock::now();
  options.on_improvement = [&](const Circuit &graph) {
    double now = elapsed(start);
    for (auto &[t, best] : checkpoints) {
      if (now <= t) {
        best = graph;
      }
    }
  };
  Circuit best = opening;
  if (initial > 0) {
    best = opening->optimize_qalm(
        rules, initial * 1.05, input, "", false, nullptr, seconds, "", false,
        start, /*initial_pool_size=*/1, /*exploration_pool_size=*/3,
        /*exploration_steps=*/3, /*repeat_tolerance=*/1.5f,
        /*exploration_increase=*/false, /*only_do_local_transformations=*/true,
        /*two_way_rotation_merging=*/false, /*enqueue_intermediate=*/false,
        seed, /*end_pass_on_empty_queue=*/false, options);
  }
  const double search_s = elapsed(start);
  if (stats.roqc_calls != 0) {
    throw std::logic_error("Unexpected in-loop ROQC call");
  }
  const auto closing_start = Clock::now();
  auto result = simplify(best);
  const double closing_s = elapsed(closing_start);
  save(result, output);
  if (best != result) {
    save(best, output + ".pre");
  }
  for (const auto &[t, g] : checkpoints) {
    save(g, output + ".t" + std::to_string(t));
  }
  std::cerr << "RESULT rules=" << rules.size() << " input_gates=" << initial
            << " pre=" << best->gate_count()
            << " pre_cx=" << best->specific_gate_count(GateType::cx)
            << " total=" << result->gate_count()
            << " cx=" << result->specific_gate_count(GateType::cx)
            << " timer_s=" << search_s << " final_s=" << closing_s
            << " calls=" << stats.roqc_calls << " packed=" << packed
            << " rounds=" << stats.rounds << " trials=" << stats.trials
            << " branches=" << stats.branches << " pushes=" << stats.pushes
            << " reseeds=" << stats.reseeds
            << " hit_timeout=" << stats.hit_timeout;
  for (const auto &[t, g] : checkpoints) {
    std::cerr << " snap" << t << "=" << g->gate_count();
  }
  std::cerr << '\n';
}
}  // namespace

int main(int argc, char **argv) try {
  ParamInfo params;
  Context ctx({GateType::input_qubit, GateType::input_param, GateType::cx,
               GateType::h, GateType::rz, GateType::x, GateType::rx,
               GateType::ry, GateType::add},
              3, &params);
  std::cerr << std::setprecision(10);
  if (argc == 4 && std::string_view(argv[1]) == "open") {
    open_circuit(ctx, argv[2], argv[3]);
  } else if ((argc == 8 || argc == 9) &&
             std::string_view(argv[1]) == "search") {
    search(ctx, argv[2], argv[3], argv[4], argv[5], number(argv[6]),
           number(argv[7]), argc == 9 ? number(argv[8]) : 0);
  } else {
    std::cerr << "Usage: test_endpoints open INPUT START\n"
              << "       test_endpoints search START OUTPUT RULES SUITE SEED "
                 "SECONDS [MAX_ROUNDS]\n";
    return 1;
  }
  return 0;
} catch (const std::exception &e) {
  std::cerr << "test_endpoints: " << e.what() << '\n';
  return 1;
}
