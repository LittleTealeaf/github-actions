//! Sample crate for testing the cargo-gungraun action.

/// Computes the nth Fibonacci number iteratively.
pub fn fibonacci(n: u64) -> u64 {
    let (mut a, mut b) = (0u64, 1u64);
    for _ in 0..n {
        let next = a.wrapping_add(b);
        a = b;
        b = next;
    }
    a
}
