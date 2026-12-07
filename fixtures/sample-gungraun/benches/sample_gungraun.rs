use std::hint::black_box;

use gungraun::{library_benchmark, library_benchmark_group, main};
use sample_gungraun::fibonacci;

#[library_benchmark]
fn bench_fibonacci_20() -> u64 {
    fibonacci(black_box(20))
}

library_benchmark_group!(name = sample_group, benchmarks = [bench_fibonacci_20]);
main!(library_benchmark_groups = [sample_group]);
