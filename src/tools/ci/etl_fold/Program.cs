// Convert the CPU samples of an ETL trace into folded stacks
// ("process;frame;frame;... count", with frames in the order the trace
// returns them), with symbols resolved via _NT_SYMBOL_PATH.  Also print the
// number of samples per process, and per process and module of the innermost
// frame.
//
// Usage: etl_fold trace.etl out.folded[.gz]

using System;
using System.Collections.Generic;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Text;
using Microsoft.Windows.EventTracing;
using Microsoft.Windows.EventTracing.Cpu;
using Microsoft.Windows.EventTracing.Symbols;

class Program
{
	static int Main(string[] args)
	{
		var settings = new TraceProcessorSettings { AllowLostEvents = true };

		using (ITraceProcessor trace = TraceProcessor.Create(args[0], settings))
		{
			var pendingCpu = trace.UseCpuSamplingData();
			var pendingSymbols = trace.UseSymbols();

			trace.Process();

			pendingSymbols.Result.LoadSymbolsForConsoleAsync(
				SymCachePath.Automatic, SymbolPath.Automatic).GetAwaiter().GetResult();

			var folded = new Dictionary<string, long>();
			var perProcess = new Dictionary<string, long>();
			var perModule = new Dictionary<string, long>();
			var sb = new StringBuilder();
			long total = 0;

			foreach (ICpuSample sample in pendingCpu.Result.Samples)
			{
				string proc = sample.Process?.ImageName ?? "?";

				total++;
				perProcess[proc] = perProcess.GetValueOrDefault(proc) + 1;
				string innermost = null;

				sb.Clear();
				sb.Append(proc);
				if (sample.Stack != null)
				{
					foreach (var frame in sample.Stack.Frames)
					{
						if (innermost == null)
							innermost = frame.Image?.FileName ?? "?";
						sb.Append(';');
						sb.Append(frame.Image?.FileName ?? "?");
						sb.Append('!');
						sb.Append(frame.Symbol?.FunctionName ?? "?");
					}
				}
				string module = proc + " " + (innermost ?? "?");
				perModule[module] = perModule.GetValueOrDefault(module) + 1;

				string key = sb.ToString().Replace(' ', '_');
				folded[key] = folded.GetValueOrDefault(key) + 1;
			}

			Stream output = File.Create(args[1]);
			if (args[1].EndsWith(".gz"))
				output = new GZipStream(output, CompressionLevel.Optimal);
			using (var w = new StreamWriter(output))
			{
				foreach (var kv in folded)
					w.WriteLine(kv.Key + " " + kv.Value);
			}

			Console.WriteLine($"{total} samples, {folded.Count} distinct stacks");
			Console.WriteLine("\nsamples per process:");
			foreach (var kv in perProcess.OrderByDescending(kv => kv.Value).Take(40))
				Console.WriteLine($"{kv.Value,10} {100.0 * kv.Value / total,6:F2}% {kv.Key}");
			Console.WriteLine("\nsamples per process and module of the innermost frame:");
			foreach (var kv in perModule.OrderByDescending(kv => kv.Value).Take(80))
				Console.WriteLine($"{kv.Value,10} {100.0 * kv.Value / total,6:F2}% {kv.Key}");
		}
		return 0;
	}
}
