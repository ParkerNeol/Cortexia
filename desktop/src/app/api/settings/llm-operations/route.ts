import { NextResponse } from 'next/server';
import {
  getLlmOperations,
  getProviders,
  saveLlmOperations,
  type LlmModelVariable,
} from '@/lib/cortexia';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

export async function GET() {
  try {
    const [operations, providers] = await Promise.all([
      getLlmOperations(),
      Promise.resolve(getProviders()),
    ]);
    return NextResponse.json({
      enabled: operations.enabled,
      operations: operations.operations,
      modelVariables: operations.modelVariables,
      providers: providers.providers,
      primaryBackend: providers.primaryBackend,
    });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 500 });
  }
}

export async function PUT(request: Request) {
  try {
    const body = (await request.json()) as {
      enabled?: unknown;
      operations?: unknown;
      modelVariables?: unknown;
    };
    if (!body.operations || typeof body.operations !== 'object' || Array.isArray(body.operations)) {
      return NextResponse.json({ error: 'operations 必须是对象' }, { status: 400 });
    }
    saveLlmOperations({
      enabled: body.enabled !== false,
      operations: body.operations as Record<
        string,
        {
          backend?: string;
          model?: string;
          fallback_backend?: string;
          fallback_model?: string;
          model_variable?: string;
          fallback_model_variable?: string;
          backstop_backend?: string;
          backstop_model?: string;
          backstop_model_variable?: string;
          tier?: string;
        }
      >,
      modelVariables: Array.isArray(body.modelVariables)
        ? (body.modelVariables as LlmModelVariable[])
        : [],
    });
    const operations = await getLlmOperations();
    return NextResponse.json({
      enabled: operations.enabled,
      operations: operations.operations,
      modelVariables: operations.modelVariables,
    });
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return NextResponse.json({ error: message }, { status: 400 });
  }
}
