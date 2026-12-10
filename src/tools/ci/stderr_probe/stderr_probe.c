/*
 * XXX experiment: write records to stderr and report, on stdout, how long
 * that took.  Used by stderr_probe.py to see how stderr writes of Windows
 * programs behave depending on the stdio buffering mode, the write pattern
 * and where stderr goes.
 *
 * usage: stderr_probe <default|nbf|fbf> <dots|lines|crtline> <count> <max_seconds>
 *
 * dots:    one 1-byte fwrite() per record, like libpq_pipeline's progress dots
 * lines:   three fwrite() calls per record, like pg_log_generic_v() does via
 *          PG's own fprintf(): "progname:", " ", "message\n"
 * crtline: one CRT fprintf() call per record
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <io.h>
#include <windows.h>

int
main(int argc, char **argv)
{
	const char *mode;
	const char *pattern;
	int			count;
	double		max_seconds;
	LARGE_INTEGER freq,
				start,
				now;
	int			done;
	double		ms;
	char		line[128];

	if (argc != 5)
	{
		fprintf(stderr, "usage: %s <default|nbf|fbf> <dots|lines|crtline> <count> <max_seconds>\n", argv[0]);
		return 1;
	}
	mode = argv[1];
	pattern = argv[2];
	count = atoi(argv[3]);
	max_seconds = atof(argv[4]);

	if (strcmp(mode, "nbf") == 0)
		setvbuf(stderr, NULL, _IONBF, 0);
	else if (strcmp(mode, "fbf") == 0)
		setvbuf(stderr, NULL, _IOFBF, 4096);
	else if (strcmp(mode, "default") != 0)
	{
		fprintf(stderr, "unknown mode %s\n", mode);
		return 1;
	}

	QueryPerformanceFrequency(&freq);
	QueryPerformanceCounter(&start);
	for (done = 0; done < count;)
	{
		if (strcmp(pattern, "dots") == 0)
			fwrite(".", 1, 1, stderr);
		else if (strcmp(pattern, "lines") == 0)
		{
			int			n = snprintf(line, sizeof(line), "message number %d of the probe\n", done);

			fwrite("probe:", 1, 6, stderr);
			fwrite(" ", 1, 1, stderr);
			fwrite(line, 1, n, stderr);
		}
		else if (strcmp(pattern, "crtline") == 0)
			fprintf(stderr, "probe: message number %d of the probe\n", done);
		else
		{
			fprintf(stderr, "unknown pattern %s\n", pattern);
			return 1;
		}
		done++;

		QueryPerformanceCounter(&now);
		if ((double) (now.QuadPart - start.QuadPart) / freq.QuadPart > max_seconds)
			break;
	}
	fflush(stderr);
	QueryPerformanceCounter(&now);
	ms = (double) (now.QuadPart - start.QuadPart) * 1000.0 / freq.QuadPart;

	printf("mode=%s pattern=%s records=%d ms=%.1f per_record_ms=%.4f stderr_filetype=%lu isatty=%d\n",
		   mode, pattern, done, ms, ms / done,
		   (unsigned long) GetFileType(GetStdHandle(STD_ERROR_HANDLE)),
		   _isatty(2) != 0);
	fflush(stdout);
	return 0;
}
